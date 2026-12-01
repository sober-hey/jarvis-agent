# WorkBuddy 账号池（执行部工人）

把 Sir 的 4 个 WorkBuddy（腾讯 CodeBuddy）账号做成 JARVIS 服务器上可派活的工人：
不依赖 Mac、额度耗尽自动换号、令牌自动续期。本文只描述已落地的实现与验证边界；
没验过的部分写在「已知限制」里，不要当成已完成。

## 装在哪儿

| 项 | 值 |
|---|---|
| 运行环境 | `/opt/jarvis-cbc`（root 所有，jarvis 可执行） |
| node | `/opt/jarvis-cbc/node-v24.21.0-linux-x64`（官方二进制，sha256 `fd8e59d5…f56cb2d6`，与 nodejs.org `SHASUMS256.txt` 比对通过） |
| CLI | `@tencent-ai/codebuddy-code@2.161.4`（与 Mac 现网同版本），入口 `/opt/jarvis-cbc/bin/codebuddy`；**sha512 钉死在脚本里**（见下） |
| PATH 软链 | `/usr/local/bin/{node,npm,npx,codebuddy,cbc}`（已存在且非软链的同名文件不覆盖） |
| 安装脚本 | `scripts/install_codebuddy.sh`（幂等；`--check` 只查不写、`--force` 重装 CLI） |
| 账号库 | `/etc/jarvis/wb-accounts.json`（jarvis:jarvis 0600，4 个号） |
| 冷却状态 | `/var/lib/jarvis/loop-data/company/wb-pool-state.json`（0600，原子替换，flock 保护） |
| 续期锁 | `/var/lib/jarvis/loop-data/company/wb-refresh.lock` |

服务器上没有 node/npm，所以 node 走官方二进制并校验哈希。**CLI 包的完整性也钉死了**
（红队 r5 high：以 root 从可配置的 npm 源装「固定版本」但没校验字节，等于把 root 交给
镜像/DNS/同版本替换）：

- `CBC_VERSION=2.161.4` 与 `CBC_INTEGRITY=sha512-JBoVzj8r…mXg==` 是脚本里的**硬编码常量**，
  不接受环境变量覆盖（`NODE_VERSION` / `NODE_SHA256` 同理）。
- 先把 tarball 下到本地 → 用 `openssl dgst -sha512`（base64 形态）与 `sha512sum`（hex 形态）
  两条独立实现交叉校验 → 再 `npm install <本地 tgz>`。装的就是校验过的那份字节。
- 装完把 `/opt/jarvis-cbc/lib/node_modules/@tencent-ai/codebuddy-code` 与 tarball 解出来的
  `package/` 逐文件 sha256 对比（2026-10-30 实测 2879 个文件全等）。
- 依赖：官方包**没有**随包 lockfile（`package.json` 只有 `@agentclientprotocol/sdk-server`
  与 `@openai/agents-core` 两条），所以依赖树靠 npm 自带的完整性校验（npm 对元数据里每个
  `dist.integrity` 逐包验 sha512，被改过的 tarball 装不上）。生产默认源固定为
  `registry.npmjs.org`；换镜像必须显式 `CBC_ALLOW_REGISTRY_OVERRIDE=1`，且 CLI 包本身仍按
  钉死的 sha512 校验 —— 换源改不了最终字节。
- `--check` 只读、不重装、不写 `/opt/jarvis-cbc`：核对 node/CLI 版本、registry 元数据
  integrity、tarball 字节、已装文件逐字节；任一项过不了 `exit 1`。

## 工人怎么干活（`packaging/wb_pool.py`）

```python
import wb_pool
result = wb_pool.run(
    "把这三份公告整理成对照表",           # 任务文本
    model="deepseek-v4.1-flash",          # 云端模型名（也接受 "wb:xxx" 前缀）
    effort="high",                        # low/medium/high/max；不认识的值不外传
    workdir=task_dir,                     # 任务独立目录（必须在 task_root 之下）
    task_root=data_root/"tasks",           # 默认 /var/lib/jarvis/loop-data/tasks
    timeout=1800,
    allow_write=False,                    # True 才给 CLI 加 -y（真读写工作目录）
    sandbox=True,                         # 默认开：bwrap 空根牢笼（见下节）
)
# {"ok": bool, "account_index": int|None, "model": str, "model_source": str,
#  "model_requested": str, "model_mismatch": bool, "models_seen": [...], "rc": int|None,
#  "output": str, "error_class": str, "elapsed": float, "attempts": [...]}
```

每次尝试起一个独立 CLI 子进程：

```
codebuddy -p --model <m> --output-format json --autocompact auto [-y] [--effort <e>]   # 任务走 stdin
```

- 输出必须用 `--output-format json`：2.161.4 的 assistant 消息里 `providerData.model` 是
  **服务端解析后**的模型（实测 `--model fast-model` 回报 `glm-5.3-flash`，而
  `requestModelId` 仍是 `fast-model`），正文在 `type=result` 的 `result` 字段。
  `stream-json` 的 `model`/`modelUsage` 只是回显请求名，不能当证据。`model_source`：
  `reported`（有服务端字段，采信）/ `requested_trusted`（没有字段，但显式 `--model`、
  rc=0、名字在 CLI `--help` 的支持列表里）/ `unknown`（其余，调用方按未知处理）。
  与请求不一致时照样按 `reported` 记账，`model_requested`/`model_mismatch` 留审计。
- **别名解析表**（`wb_pool.ALIAS_MODELS`）：只登记实测过的「请求别名 → 具体模型」
  （`fast-model` → `glm-5.3-flash`）。`company_runner` 执行前用它做独立性预检
  （计划请求的别名与红队同族 → 一步都不跑）；表里没有的别名（如 `default-model`）
  按**未知**处理，绝不当成「已证明不同」。
- 期望 JSON 却解析不出（CLI 升级改格式、输出被截断）→ `error_class="bad_output_format"`，
  绝不把半截 JSON 当答案交付。

- 任务正文经 **stdin** 传给 CLI（`-p` 不带提示词参数时 CLI 从 stdin 读），**不放 argv**：
  同机任何进程都能读进程列表。实测 `echo 只回一个字：好 | codebuddy -p --model
  deepseek-v4.1-flash` → rc=0、输出「好」。**没有 argv 口子**：`JARVIS_WB_PROMPT_VIA`
  已删除，`run(prompt_via="argv")` 会被拒绝并告警（红队 r5 medium：可配置的排障开关就是
  可配置的泄露旁路）。
- 令牌只经环境变量 `CODEBUDDY_AUTH_TOKEN="Bearer …"` 注入；**绝不** 用 `CODEBUDDY_API_KEY`
  （对 OAuth 令牌无效，实测 401），子进程环境里显式剔除。
- **代理环境变量默认全部剔除**（红队 r5 medium）：`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/
  `NO_PROXY` 及大小写变体一律不传（代理 URL 常带用户名密码，那是别家基础设施凭据）。
  真要代理就显式 `JARVIS_WB_PROXY=http://proxy:3128`（不带凭据才生效，带凭据拒绝并告警）。
  白名单里的 CA 变量只放行「文件存在且是 PEM 证书」的路径，指向私钥的不传。
- 每次尝试独立的 `CODEBUDDY_CONFIG_DIR` / `HOME` / `XDG_CONFIG_HOME`，跑完即删；
  并发进程互不共享登录态。
- **同号互斥**：每号一把 `flock`（`<state>.acct-<key>.lock`，非阻塞）。号被别的进程占着就
  换下一个号；全被占用才排队（`JARVIS_WB_BUSY_WAIT`，默认 60 秒，`JARVIS_WB_BUSY_POLL`
  默认 0.5 秒轮询），超时返回 `error_class="busy"`。**占用不是耗尽**，不写冷却。
- 成败只看 `rc == 0` 且 stdout 非空 —— 坏令牌的 401 只写 stderr、stdout 空、rc 仍是 0。
- 换号顺序按状态文件里的 `cursor` 环绕，跳过冷却中的号；换号之间默认停 2 秒 + 0–0.5 秒抖动
  （`JARVIS_WB_ACCOUNT_GAP` 可调），避免四个号在同一秒连着撞。
- **脱敏**：所有对外返回与落盘的文本统一过 `redact` —— 先替换**池里所有号**的 access/refresh
  字面值（含 `Bearer ` 前缀与 URL 编码形态），再抹掉每个令牌 **任意 ≥12 字符的片段**
  （正文被截断后只剩半截令牌时，完整字面值对不上，通用规则也未必命中），最后套
  `Bearer <…>`、「40 字符以上、大小写+数字混排」与「48 字符以上的纯小写 hex」规则，
  替换成 `[REDACTED]`。所有截断都是**先脱敏再截断**：反序会把令牌切成查不出来的碎片。
  40 字符的 sha1/md5 仍然放过（git 版本号、内容摘要要能原样出现在答案里）。

### 沙箱：CLI 关在空根牢笼里（`packaging/wb_sandbox.py`）

第三方 CLI 不能以 worker 身份在宿主机上裸跑 —— 它读得到 jarvis 读得到的账号库
（`/etc/jarvis`）、生产代码（`/opt/jarvis`）和生产数据（`/var/lib/jarvis`）。所以每次
尝试都用 bwrap 起一个**空根文件系统**（tmpfs），只挂这些东西：

| 挂载 | 内容 | 权限 |
|---|---|---|
| `/usr` `/bin` `/sbin` `/lib*` | 运行库与 node 需要的系统目录 | 只读 |
| `/etc/{resolv.conf,hosts,host.conf,nsswitch.conf,gai.conf,passwd,group}` `/etc/ssl` `/etc/pki` `/etc/ld.so.{cache,conf}` `/etc/ld.so.conf.d` | DNS、用户库、CA 证书、动态链接器缓存 | 只读 |
| `/opt/jarvis-cbc` | CLI 安装根（bin/lib/node） | 只读 |
| 任务工作目录 | 本次任务目录 | `allow_write=True` 才读写，否则只读 |
| 本次尝试的 HOME / 配置目录 | `CODEBUDDY_CONFIG_DIR`、`HOME`、`XDG_*`（在任务 tmp 下，跑完即删） | 读写 |
| `/proc`（新 PID 命名空间）/ `/dev` / `/tmp`（私有 tmpfs） | 最小设备与临时空间 | — |

**不挂**：`/etc/jarvis`、`/var/lib/jarvis`、`/opt/jarvis`、`/root`、`/home`、`/var/tmp`
（任务目录除外）。网络保留（`--share-net`）。`--unshare-pid` 让 CLI 看不到宿主进程表，也就
读不到别的账号 CLI 的 `/proc/<pid>/environ`；`--cap-drop ALL` 去掉多余能力。

#### 挂载参数本身也过闸（红队 r5 high）

「空根 + 白名单」只在**参数可信**时才成立：`workdir` 是调用方可控的，传 `/etc/jarvis`
就能把账号库原样挂进笼子，`allow_write=True` 时还是可写挂载。所以 `wrap()` 和
`wb_pool.run()` 两层都校验，任何一条不满足就 **不构造命令行、不起进程**，返回
`error_class="workdir_refused"`（`refusal` 是稳定短码，路径只进日志）：

| 检查 | 规则 | 短码 |
|---|---|---|
| 位置 | realpath 必须严格在任务根之下（默认 `/var/lib/jarvis/loop-data/tasks`，`JARVIS_WB_TASK_ROOT` 或 `task_root=` 可改） | `outside_task_root` / `is_task_root` |
| 符号链接 | 从任务根到目标的每一段都不能是软链（指向根内也不行） | `symlink_in_workdir` |
| 逃逸 | 解析后的 realpath 仍须落在任务根内 | `outside_task_root` |
| 属主 | 目录属主 = 运行用户（jarvis） | `workdir_owner_mismatch` |
| 任务根自身 | 存在、真目录、非软链、属主正确、不能是 `/etc` `/opt` `/root` `/home` `/var/lib/jarvis` 这类目录 | `task_root_*` |
| 可写挂载 | 只允许任务根内，或本次尝试的私有 scratch 目录（不许把 `/tmp` 整个挂进去） | `writable_outside_task_or_scratch` |
| 只读挂载 | CLI 安装根可以；`/etc`、`/var/lib/jarvis`、`/opt/jarvis`、`/root`、`/home` 一律拒绝（只读也能把账号库递进去） | `sensitive_read_only` |

`task_workers.run_workbuddy_step()` 把 `<data_root>/tasks` 作为 `task_root` 传下去，所以生产
路径（`<data_root>/tasks/<task_id>/<attempt_id>`）天然合规；测试或排障要换根，显式传
`task_root=`，不要靠放宽检查。

- `allow_write=False` 时，`-y` 只是「请求」，**只读挂载才是「写不了」**（实测 `EROFS`）。
- 非安装位的 CLI（测试替身）只绑它自己那一棵子树，不会把 `/tmp` 或账号目录带进去。
- `wb_sandbox.available()` 用真实构造探测；不可用时 `wb_pool.run` 直接返回
  `error_class="sandbox_unavailable"`，**绝不退回宿主机直跑**。
- `EngineExecutor` 也把「bwrap 可用」当成 WorkBuddy 步骤的前提（`NotDispatched`），
  不再在沙箱检查之前就分派。
- 排障开关：`JARVIS_WB_SANDBOX=0` 只用于临时定位（会让 CLI 回到宿主机，等于放弃这层隔离）。

### 错误码口径

| 码 | 含义 | 处置 |
|---|---|---|
| `14018` | 个人额度耗尽（最常见） | 换号，冷却 6 小时 |
| `14001` / `14019` / `14012`–`14014` | 额度相关 | 换号，冷却 6 小时 |
| `14003`、HTTP 429 | 限流 | **不算耗尽**，冷却 30 秒后可用 |
| 401/403、`unauthorized` | 令牌失效 | 冷却 30 分钟（等续期 timer 换新令牌） |
| rc=0 但空输出 | 坏令牌/静默失败 | 记 `empty_output`，换号 |
| 超时 / CLI 崩 | 与账号无关 | 直接失败，不再浪费别的号 |
| `workdir_refused` | 工作目录/挂载越界（见上节） | **一次 CLI 都不跑**；调用方修目录或任务根，不许放宽检查 |

业务码要递归归一化三种已知形状：`{"code":14018}`、`{"error":{"code":"14018"}}`、
`{"error":{"data":{"code":14018}}}`。成功产物里出现的数字（比如答案恰好是 429）
不会被误判成限流：`rc == 0` 时只信 stderr。

四个号都撞过额度墙后，6 小时内再派活会**快速失败**（`error_class="all_cooling"`），
不会拿四个号各撞一次。

## 令牌续期（`packaging/wb_refresh.py` + `deploy/systemd/jarvis-wb-refresh.*`）

- 接口：`POST https://www.codebuddy.cn/v2/plugin/auth/token/refresh`
  - 头：`X-Refresh-Token: <refresh_token>`、`X-Auth-Refresh-Source: plugin`、
    `Content-Type: application/json`、`Accept: application/json`（有 domain 时带 `X-Domain`）
  - body：`{}`
  - 响应：`{"data":{"data":{"access_token","refresh_token","expires_in","refresh_expires_in",…}}}`
    （也兼容 `{"data":{…}}` 与扁平形状）
- 来源：官方 CLI `@tencent-ai/codebuddy-code@2.161.4` 的 `dist-server/codebuddy.js` /
  `dist/codebuddy.js` 中 `AccountScopedExternalLinkAuthenticationProvider.refreshSession`；
  `workbuddy-switch` 的 npm 包本体只是壳（`bin/workbuddy-switch.js` 调
  `node_modules/workbuddy-switch-darwin-arm64/bin/wb-switch-darwin-arm64`），
  其二进制里同样出现 `https://www.codebuddy.cn` + `/v2/plugin` + `X-Refresh-Token`
  + `X-Auth-Refresh-Source`。
- 阈值：access 剩余 < 7 天，或 refresh 剩余 < 20 天 → 刷新；refresh 剩余 < 10 天
  或刷新失败 → 用 `/usr/local/bin/jarvis-notify` 给 Sir 发邮件，正文只写「第几个号」。
- 写回账号文件：**每个号刷新成功就立刻落盘**（文件锁内重读文件 → 只替换该号 → 写临时文件 +
  fsync 文件与目录 → `os.replace`，0600），不等整个循环结束。服务端在刷新那一刻已经把
  refresh token 轮换掉了，新值只留在内存里就等于随时会丢（下一个号卡住被 `TimeoutStartSec`
  杀掉、进程被重启都算）。写回失败立即发邮件告警并**停止后续刷新**，不让更多号被轮换却落不了盘。
  刷新失败绝不覆盖旧令牌。
- 手动 dry-run（只判断、不联网、不写文件）：

  ```bash
  sudo -u jarvis /opt/jarvis/.venv/bin/python -B /opt/jarvis/packaging/wb_refresh.py --dry-run
  ```

- 部署 timer（本次**没有**在服务器上启用，原因见「已知限制」）：

  ```bash
  install -m 644 deploy/systemd/jarvis-wb-refresh.service /etc/systemd/system/
  install -m 644 deploy/systemd/jarvis-wb-refresh.timer   /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now jarvis-wb-refresh.timer
  ```

## 接进公司架构

`packaging/task_workers.py` 的 `EngineExecutor` 在起 bwrap 引擎之前先看这一步：

- `provider == "workbuddy"`，或 `model_id` 以 `wb:` 开头 → 走 `wb_pool.run`（CLI 在
  `wb_sandbox` 的空根牢笼里跑）；这一步排在同一条「bwrap 可用」检查之后，沙箱能力不具备时
  直接 `NotDispatched`，不会退化成宿主机执行；
- `model_id` 去掉可选的 `wb:` 前缀后原样使用：`{"provider":"workbuddy","model_id":"space-bunny"}`
  就是 `space-bunny`，不会静默换成默认模型；
- 工作目录是该任务自己的目录；`allow_write` 必须由步骤显式给出真布尔（`validate_company_step`
  拒掉字符串形式，因为 `"false"` 在 Python 里是真值）；
- `moa=True` 与 WorkBuddy 组合直接判错（CLI 不做 MoA），不静默忽略；
- 池子全耗尽 / 超时 / 空输出 → `NotDispatched`，任务明确失败，交上级换通道；
- 其它 provider 的代码路径一个字节没改。

`company_runner` 计划里的一步长这样：

```json
{"role": "执行部", "goal": "写一份对照表", "provider": "workbuddy",
 "model_id": "wb:deepseek-v4.1-flash", "effort": "high",
 "allow_write": true, "moa": false, "needs_redteam": true}
```

CEO 侧的白名单也得放行，否则计划在校验阶段就会被拒（`company_ledger.allowed_*`）：

```json
{"models": {"allow": ["wb:deepseek-v4.1-flash", "wb:space-bunny"]},
 "providers": {"allow": ["workbuddy"]}}
```

`allow_write` 必须是 JSON 布尔；字符串 `"false"` 会在 `submit_company_step` 落账前被拒
（Python 里 `bool("false")` 是 `True`，这会把只读步骤变成真写盘）。

### 关于 `model_roster`

本仓库**没有** `model_roster` 模块（`packaging/model_registry.py` 是研究元数据 SQLite，
`model_group.py` 是模型分组；`chat_entry`/`product_config` 只接受
`api_mode ∈ {chat_completions, responses}`，没有 `cli` 这种 route）。因此：

- 现阶段 WorkBuddy 只能通过公司步骤的 `provider/model_id` 标记进入，不能作为普通对话路由；
- 将来若有 roster，登记 relay 的方式是：`provider="workbuddy"`、`api_mode="cli"`、
  `model_id="wb:<云端模型名>"`、`base_url=None`（没有 HTTP 端点）、
  `requires_workdir=True`、`supports_tools=False`；roster 侧必须把 `cli` 当合法 api_mode
  并路由到 `wb_pool.run`。在 roster 落地前，不要把它写进 `config.yaml` 或 provider 白名单。

## 验收证据（2026-10-30，服务器 47.113.225.155）

- 真实调用（沙箱内，以 jarvis 身份跑）：`wb_pool.run("只回一个字：好",
  model="deepseek-v4.1-flash", allow_write=False, sandbox=True)` →
  `ok=true, account_index=0, rc=0, error_class=ok, elapsed=6.85s，wall=6.9s`，输出 `好`。
- 同一个笼子里跑探针：`uid=995`（jarvis），`ls -d /etc/jarvis` → `No such file or directory`；
  同一账号在宿主上 `runuser -u jarvis -- ls /etc/jarvis` 是**列得出来**的（负控：藏起来的是
  挂载命名空间，不是文件权限）。
- 令牌续期 dry-run（以 jarvis 用户、读生产账号库）：
  `runuser -u jarvis -- /opt/jarvis/.venv/bin/python -B wb_refresh.py --dry-run`
  → 四个号「access 29.6–30.0 天 / refresh 59.6–60.0 天 → 无需刷新」，rc=0；
  账号文件 mtime 与大小在运行前后完全一致（未写、未联网）。
- 测试（r5 后重跑）：`../srvtest.sh wb10 -o addopts= packaging/test_wb_pool.py
  packaging/test_wb_refresh.py packaging/test_integration_contract.py
  packaging/test_task_workers.py` → `171 passed, 1 skipped, 366 subtests passed`，
  pytest-exit=0（1 skipped = 需要 root 才能 chown 的属主负控）。用例覆盖：沙箱里读不到
  `/etc/jarvis`/账号库/诱饵文件（含同一探针不套沙箱的负控）、`allow_write` 只读/可写两种挂载、
  私有 HOME 可写、PID 命名空间、超时能掐掉沙箱内进程、沙箱不可用 fail closed（一次 CLI 都不跑、
  不动冷却状态）、令牌截断/中段片段不外泄、冷却在持锁时落盘（含「摘掉落盘就查不到」的负控）、
  续期首号落盘早于次号、被打断后轮换令牌仍在盘上、落盘失败告警并停止。
- **r5 workdir 边界（新增 16 条）**：任务根外的目录、`/etc` `/root` `/home` `/var/lib/jarvis`
  `/opt` 当工作目录、指到任务根外的软链、指到任务根内的软链、不存在的目录、属主不符、
  `writable` 指 `/etc` `/usr`、把整个 scratch 根挂可写、`read_only` 指 `/etc` `/root` `/home`
  —— 全部 `workdir_refused`、`attempts=[]`、一次 CLI 都不跑；负控是「同一目录放进任务根就必须
  跑起来」「任务目录本身可写必须允许」「CLI 安装根只读挂载必须允许」。
- **r5 真实链路复测（jarvis 身份，临时任务根 `/var/tmp/wb10tasks`，未碰生产数据）**：
  `wb_pool.run("只回一个字：好", workdir=<任务根>/job1)` → `ok=true, account_index=0,
  error_class=ok, elapsed=7.45s`，输出 `好`；同一进程里 `workdir="/etc/jarvis"` →
  `workdir_refused / outside_task_root / attempts=[]`。以 jarvis 直接调
  `check_workdir("/var/lib/jarvis/loop-data/tasks/t-47bbc6eac78a", ".../tasks")` → 接受；
  `/etc/jarvis`、`/var/lib/jarvis`、`/opt/jarvis`、`/root`、`/home` → 全部
  `outside_task_root`；`task_root="/etc"` → `task_root_sensitive`。
- **r5 CLI 包完整性（`--check`，只读）**：`PASS node v24.21.0`、`PASS codebuddy 2.161.4`、
  `PASS registry 元数据 integrity 与钉死常量一致`、`sha512 校验通过`、`安装树校验通过：
  2879 个文件与钉死制品逐字节一致`，exit=0。负控：改坏钉死的 integrity → `FAIL`、exit=1；
  `NPM_REGISTRY` 换成镜像但不带 `CBC_ALLOW_REGISTRY_OVERRIDE=1` → 直接拒绝；把安装树里一个
  文件改一个字节（硬链接副本，未动生产）→ `sha256sum -c` 报 `FAILED`、exit=1，而未改动的同一
  棵树 exit=0。另在临时 prefix 实测「本地 tarball 安装」：npm 装出 2.161.4，安装树与 tarball
  2879 个文件全等。

## 已接受的残余风险（写清楚，别让下一轮评审当成新发现）

来源：`redteam-accepted-risks.md`（Sir 2026-10-30 裁决）。同一问题再次出现、且没有新的
攻击路径时只能列 low 并标注「已接受」。

1. **CLI 持有本号令牌并能联网（清单第 3 条）** —— 已接受，**不修**。理由：令牌鉴权 +
   访问云端模型是这个 CLI 的工作前提；`CODEBUDDY_AUTH_TOKEN` 是它唯一接受的通道，
   `--share-net` 也是必需的。已经做到的：令牌只经环境变量、空根牢笼、看不到其他凭据和
   宿主进程（PID 命名空间）。仍然成立的：CLI 自己或它派生的工具进程能读本号令牌并发往
   任意端点 —— 这是「CLI 能用」的代价。缓解：令牌可轮换、续期失败告警（`wb_refresh`）。
   不同 UID 的凭据代理需要 CLI 支持，它没有。
   代码里同一句话写在 `wb_pool.self_evaluate()` 与 `wb_sandbox.self_evaluate()` 的
   `known_limitations` 里（带 `ACCEPTED RESIDUAL RISK #3` 前缀），便于自检时直接看到。
2. **同进程内代码注入 / 底线规则经回执放松 / root 只读范围 / <1s 时序抖动** —— 清单第
   1、2、4、5 条，本轮不涉及，若再现按同规则处理。

## 已知限制（交付时必须一起说）

- **生产未部署（代码合并 ≠ 上线）**：本次只装了 `/opt/jarvis-cbc` 这个新组件，没有改
  `/opt/jarvis`、没重启任何 jarvis-* 服务、没写 `/var/lib/jarvis` 生产数据（冷却文件在
  测试里都用临时目录）。分支合并发布后 timer 才有意义，所以 timer 没在服务器上 enable。
  红队 r5 指出「文档说自动续期 + 账号池，交付却没部署」—— 这条只能靠真实发布动作修，
  本轮不改生产（Sir 的约束：不碰 `/opt/jarvis`、不重启服务、不碰生产数据）。因此把发布
  步骤写成可审计闸门，**没走完就不算上线**：

  ```bash
  # 1) 代码发布（维护窗口，Sir 批准后）
  git -C /opt/jarvis fetch && git -C /opt/jarvis checkout <release-tag>
  /opt/jarvis/.venv/bin/python -m pytest -q packaging/test_wb_pool.py packaging/test_wb_refresh.py
  # 2) CLI 完整性门（只读，必须全 PASS、exit 0）
  bash scripts/install_codebuddy.sh --check
  # 3) 账号库权限（4 个号，jarvis:jarvis 0600）
  install -o jarvis -g jarvis -m 600 /dev/null /etc/jarvis/wb-accounts.json
  # 4) 续期 timer
  install -m 644 deploy/systemd/jarvis-wb-refresh.service /etc/systemd/system/
  install -m 644 deploy/systemd/jarvis-wb-refresh.timer   /etc/systemd/system/
  systemctl daemon-reload && systemctl enable --now jarvis-wb-refresh.timer
  # 5) 验收：一次真实轮换 + 一次真实任务（不是 dry-run）
  journalctl -u jarvis-wb-refresh.service -n 20
  sudo -u jarvis /opt/jarvis/.venv/bin/python -B -c 'import sys; sys.path.insert(0,"/opt/jarvis/packaging"); import wb_pool; print(wb_pool.run("只回一个字：好", workdir="<任务目录>"))'
  ```

  第 2 步不过就不许继续（`--check` 会核对 registry 元数据、tarball 字节和已装文件）；第 5
  步没做，就不能在汇报里说「自动续期已上线」。
- **续期路径只做了 dry-run**：接口形状来自读官方源码，没拿真令牌换过一次。
  真正的轮换验收应在维护窗口做一次，并观察账号文件是否仍可用。
- **双写分叉**：服务器续期后，Mac 上 `workbuddy-switch` 手里的 refresh token 会过期；
  一旦启用 timer，以服务器副本为准。若还要在 Mac 上用同一个号，重新扫码登录即可。
- **提示词可见性**：任务正文已改走 stdin（argv 通道已删除），argv 里只剩型号/开关和工作目录。
- **令牌环境变量 + 联网**：见「已接受的残余风险」第 1 条（清单第 3 条，已接受不修）。
- **工作目录边界**：任务目录必须在 `<data_root>/tasks` 下，且不是软链、属主是 jarvis；
  `outside_task_root` / `symlink_in_workdir` 会让这一步直接 `workdir_refused` 失败。
- **代理**：默认不传任何代理变量；需要出网代理就设不带凭据的 `JARVIS_WB_PROXY`。
- **白名单是手工维护的**：CLI 升级后如果需要新的宿主路径（比如换 CA 目录或增加系统库），
  沙箱会直接失败（fail closed），不会静默降级。加路径只改 `wb_sandbox.READ_ONLY_*`。
- **单请求串行**：同号由 flock 互斥，多路并行会各占一个号（每个进程各占一份 CLI 内存，
  服务器 7.3G）；号不够时排队到 `JARVIS_WB_BUSY_WAIT` 超时，对外报 `busy`。
- **封号风险**：账号池只在额度耗尽/令牌失效时换号，换号间隔 2 秒 + 抖动，
  同号失败后冷却 6 小时；没有做「同号高频重试」，也没有轮询余额。真实封号策略由腾讯决定，
  这里只能降低「四个号同时被判定异常」的概率。
