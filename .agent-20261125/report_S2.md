# S2 报告：录音跨设备号接管（同 recording_id + 同 manifest）

日期：2026-11-25　执行者：Hermes（S2）
仓库：`/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（分支 `feature/k3.1-control-plane`）
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`（3.12 / pytest 9.1）

结论：**做完了**。换设备号后同一个 `recording_id` 现在可以被同一 owner 的新设备号"接管"：
音频一个字节都不搬、只把分片所有权与续传状态迁过来，返回 `200 + adopted: true +
resumed_from_index: N`；manifest 不一致仍按既有 409 拒绝；不同 owner 不许接管；
接管后 `complete` 照旧走到 `completed`。全文件 **443 passed**，无回归。

> 说明：任务书写的路径是 `packages/…`，仓库里实际目录是 `packaging/…`（`before/` 快照也叫
> `packaging__recording_upload.py`）。本次只改了点名的这两个文件，其它一律没碰：
> `git status` 里那 400+ 条未提交改动、`data*/`、`etc/`、`bin/`、`web_server.py`、
> `watch_gateway.py` 全部原样。

---

## 1. 改了哪些文件（行号）

### A. `packaging/recording_upload.py`（+卡 893 行 / − 167 行，均为本任务）

| 行号 | 改动 |
|---|---|
| 106–115 | 新增开关 `RECORDING_ADOPTION_ENABLED`（`JARVIS_RECORDING_ADOPTION`，**默认 on**）；注释写明背景、语义、关掉后完全回到改动前 |
| 393–401 | 新模块级函数 `_owner_key(owner)`：令牌主体规范化（`None`/空串 = "本机默认主体"；一边明确一边匿名 = 不匹配） |
| 928–937 | `_SCHEMA.recordings` 新增 4 列：`owner` / `chunk_dir_device` / `superseded_by` / `adopted_at` |
| 959–965 | `_RECORDING_COLUMNS` 追加同 4 列（`_row()` 才会带出来） |
| 1263–1274 | `_connect()` 的原地加列迁移（老库 ALTER 加 4 列，可空，老行 `owner=NULL`） |
| 1402–1431 | 新 `_storage_of(row, device)`：这一行的分片目录属于哪个设备号（`chunk_dir_device` 指针；**被接管的旧行返回 None**）；新 `_storage_device(device, rid)`：不持锁场景（归档/隔离/清理）读行取归属 |
| 1498–1508 | 新 `_count_entries(path)`：`delete()` 的目录计数（`None`→0，缺失→0，其它 OSError 照旧上抛） |
| 1606–1620 | 新 `_dir_belongs_to_another_row(conn, device, rid, storage)`：兜底判定"这份目录已被另一条活着的接管行指向" |
| 1622–1652 | `_expire_if_due()`：过期扫描只清**这一行指向的目录**；不拥有目录（已被接管）的行不清；被另一条 live 行指向时也拒清 |
| 1659–1671 | **`_expire_due_for_device()` 修 bug**：以前往下传的是只有 `{state, expires_at}` 的合成字典，接管之后那会让旧行"看起来仍拥有目录"→ 过期扫描会删掉新设备号正在用的音频。现在传整行（`_row()`） |
| 1698–1718 | `_create_summary(..., *, adopted=False)`：响应新增 `adopted`、`resumed_from_index`（=`_max_contiguous(have)+1`） |
| 1897–1905 | `create()` 签名加关键字 `owner: str | None = None` + docstring |
| 1991–2009 | `create()` 里插入接管分支：先找可接管的旧行，找到就 `_adopt(...)` 直接 `return 200`；找不到才走原来的建行路径 |
| 2013–2030 | 原 INSERT 增加 `owner` 列与参数（唯一的行为改动：新行记下主体；老行为不变） |
| 2043–2181 | 新增三件套：`_same_manifest(...)`（同不同一份录音）、`_adoption_candidate(...)`（挑旧行/什么时候 409）、`_adopt(...)`（原子接管事务） |
| 2317–2326 | `put_chunk()`：分片写进**这一行指向的目录**；不拥有目录的行 → 409 `recording_closed` |
| 2652–2700 | `delete()`：清的是这一行指向的目录；被接管过的旧行没有自己的音频（`media_*` 计数走 `_count_entries`，`purged=True`），**绝不清新行正在用的那份** |
| 2874–2880 | `_archive_media()`：取 `_storage_device(...)` 的 media 路径 |
| 2921–2925 | `_quarantine_media()`：同上 |
| 3175–3178 | `retry_failed_archives()`：`_purge_dir(_storage_device(...))` |
| 3388–3416, 3538 | `_run_job_inner()`：分片目录/成品音频都按 `_storage_of(row)` 解析；已被接管的行入队则只记日志、什么都不碰；收尾清理按 `storage` |

### B. `packaging/test_recording_upload.py`（+卡 381 行 / − 14 行）

| 行号 | 改动 |
|---|---|
| 24, 37 | 加 `import sqlite3`、`from unittest import mock`（文件原本在用例里局部 import，这次放模块级） |
| 314–345 | 既有 helper `create/put/put_all/complete` 加可选 `token=None`（**纯追加**，默认行为不变，用来让"设备 B"用 `phone-1` 令牌走同一套 helper） |
| 2964–3243 | 新测试类 `RecordingDeviceHandover(RecordingUploadCase)`，6 个用例（继承基线类，风格与该文件的 `RecordingLimits` / `RecordingArchivedRoute` 一致） |

新增 6 个用例（任务书点名的 4 条 + 2 条底线）：

1. `test_a_new_device_takes_over_and_does_not_reupload_earlier_chunks`（3012）
   设备 A（watch-1）传 6/8 片 → 换设备号 B（phone-1）同 id 同 manifest `create` →
   `adopted=true`、`resumed_from_index=6`、`received_bytes=6 MiB`、拿到**新** session；
   磁盘上 6 个分片仍在 A 的目录、B 名下没有新目录（**没复制音频**）；旧行 `state=expired`
   + `superseded_by=phone-1`；B 只补后 2 片 → `complete` 202 → 轮询到 `completed`；
   旧设备号再 PUT → 409 `upload_expired`（不假装成功）。
2. `test_a_different_manifest_is_still_a_conflict_and_keeps_the_old_row`（3077）
   同 id 不同 manifest → 409 `recording_conflict`；旧行仍 `uploading`、2 片都在、session 未变、
   没有为 phone-1 建行；旧设备号照常传完并 complete。
3. `test_a_different_owner_may_not_take_the_recording_over`（3107）
   `owner="sir"` 的老行 → `owner="someone-else"` 409、匿名（""）也 409；旧行 3 片完好；
   `owner="sir"` 换设备号 → 200 `adopted` / `resumed_from_index=3`。
4. `test_a_failed_handover_rolls_back_and_leaves_the_old_row_usable`（3148）
   给新设备号预埋一条 `(phone-1, rid, 0)` 分片行（chunks 主键碰撞）→ 接管事务整体回滚：
   客户端拿 503（不是假装成功）、旧行仍 `uploading`/2 片/`superseded_by IS NULL`/session 未变、
   新行没有半成品，旧设备号继续传并 complete 成功。
5. `test_the_superseded_row_never_cleans_audio_it_no_longer_owns`（3190）
   接管后把旧行拨回"活着且过期"再触发一次其过期扫描 → 409 `upload_expired`，而 A 目录里
   6 个分片一个都没少，新行照旧补片并 completed（锁死"旧行置 expired + 不清别人的目录"）。
6. `test_switch_off_keeps_the_old_behaviour`（3229）
   `RECORDING_ADOPTION_ENABLED=False` → 完全老行为：新设备号另开一单、
   `adopted=false` / `resumed_from_index=0` / `received_bytes=0`，旧行不受影响。

---

## 2. 新增 / 修改的对外契约

### 2.1 `RecordingUpload.create(device, body, *, owner=None)`（唯一签名变化，**可选关键字**）

* `owner`：令牌主体（账号 / 一台手机不断变化的设备号族）。不传 = 本机默认主体（老行为）。
* 只有 `_owner_key(a) == _owner_key(b)` 的两条行才可能互相接管；`None` 与 `""` 等价，
  但"明确主体 vs 匿名"一律不等价。

### 2.2 `POST /v1/recordings` 响应新增两个只读字段（纯追加，老客户端忽略即可）

```json
{ "…原有字段不变…", "adopted": true, "resumed_from_index": 6 }
```

* `adopted`：这条是换设备号后**接管**来的（不是新开一单）。恒有值（老路径 `false`）。
* `resumed_from_index`：服务器已有的**连续**分片数 N —— 前 N 片不用重传，从第 N 片开始传。
  新建/幂等重放路径给出 `0` 或当前续传点。

### 2.3 状态码语义（都复用既有错误码，未新增任何 code → 网关的 `NEW_CODED_ERRORS` 白名单不用动）

| 场景 | 结果 |
|---|---|
| 同 owner + 同 `recording_id` + 同 manifest（`total_sha256`/`total_bytes`/`chunk_count`/`media_layout`/分段清单）→ 接管 | `200` + `adopted:true` |
| 同 `recording_id` 但 manifest 不一致（**包括跨设备号**） | `409 recording_conflict`（既有语义，未放宽） |
| 同 id 同 manifest 但**不同 owner** | `409 recording_conflict`（不跨 owner，也不泄露旧行内容） |
| 接管事务中途失败 | `503 recording_unavailable`（宁可"暂不可用"，不假装成功；旧行仍可继续传） |
| 被接管的旧设备号继续 PUT | `409 upload_expired`；`create` 幂等重放 → 同理 |

### 2.4 数据库（原地加列，可空，向后兼容）

`recordings` 新增：`owner TEXT`、`chunk_dir_device TEXT`（音频所在目录的归属设备号＝接管指针）、
`superseded_by TEXT`（被哪个设备号接管）、`adopted_at TEXT`。老库启动时自动 ALTER；
老行三列为 NULL ＝ "自己拥有自己的目录、没被接管"，行为与改动前逐字节一致。

### 2.5 能力开关

`RECORDING_ADOPTION_ENABLED`（env `JARVIS_RECORDING_ADOPTION`，默认 `1`）。置 `0` 完全回到改动前
（用例 6 锁死）。**授权门槛 = owner 匹配 + manifest 逐项相等**，两者缺一不可。

---

## 3. 实现要点（为什么这样是原子的）

* **不搬音频，只搬指针**：新行的 `chunk_dir_device` 指向旧设备号的那个目录（`<root>/chunks/<sha256(old_device)[:16]>/<rid>`），
  分片文件原地不动；只有"分片清单"（`chunks` 表的元数据行）换到新键下。一个字节都不复制。
* **顺序照任务书**：① INSERT 新行（带指针）→ ② `INSERT … SELECT` 搬分片清单 + 删旧键 →
  ③ 最后才 `UPDATE recordings SET superseded_by=…, state='expired'`。三步一个 `BEGIN IMMEDIATE`，
  任一步失败整体 `ROLLBACK`（磁盘本来就没动过）→ 旧行原封不动、仍能继续上传。
* **旧行为什么必须置 `expired`**：留在 `uploading` 的话，72 小时后过期扫描会拿**旧设备号的路径**
  去清目录，而那正是新行现在用的音频。`expired` + `_storage_of()→None` + `_dir_belongs_to_another_row()`
  三重保护，任何一条路径都不会去删"别人的"音频（用例 5）。
* **同一进程内串行、跨进程靠 SQLite**：接管在 `self._lock` + `BEGIN IMMEDIATE` 里；
  第 ③ 步 `WHERE superseded_by IS NULL AND state='uploading'` + `rowcount != 1` → 409 回滚，
  两台设备号真的同时抢时，输的一方重发一次 `create` 就能接到赢家那行上（自愈）。
* **接管不再算一遍配额**：不写新字节，所以跳过 `_guard_new_session`（磁盘水位 + 夜间配额），
  但 `MAX_UNFINISHED_PER_DEVICE` 照旧生效。

---

## 4. 测试

跑法（全部后台，日志在 `.agent-20261125/logs/`）：

```bash
cd /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local
.venv/bin/python -m pytest packaging/test_recording_upload.py -q --no-header -p no:cacheprovider \
  > .agent-20261125/logs/S2_full.log 2>&1 &
```

* `logs/S2_full.log` —— **整个文件 443 passed**（含我新加的 6 个 + 原有全部用例）
* `logs/S2_handover_class_2.log` —— 新类单独跑（含继承来的基线用例）：91 passed
* `logs/S2_handover_6.log` —— 新类 6 个用例单独跑：6 passed in 5.48s
* `logs/S2_siblings.log` —— 相邻三个录音测试文件（gate / recovery / whitelist）全绿

### 4.1 原始输出（`logs/S2_full.log` 末 20 行）

```
........................................................................ [ 16%]
........................................................................ [ 32%]
........................................................................ [ 48%]
........................................................................ [ 65%]
........................................................................ [ 81%]
........................................................................ [ 97%]
...........                                                              [100%]
443 passed in 333.58s (0:05:33)
```

### 4.2 原始输出（`logs/S2_handover_6.log`，6 个新用例）

```
============================= test session starts ==============================
collected 6 items

packaging/test_recording_upload.py ......                                [100%]

============================== 6 passed in 5.48s ===============================
```

### 4.3 相邻文件（`logs/S2_siblings.log` 末 8 行）

```
FAILED packaging/test_recording_archive.py::MemoryIngestion::test_summary_and_points_become_facts
FAILED packaging/test_recording_archive.py::RealMemoryStoreIntegration::test_content_the_user_deleted_is_not_re_added
FAILED packaging/test_recording_archive.py::RealMemoryStoreIntegration::test_points_land_in_a_real_memory_database
FAILED packaging/test_recording_archive.py::MemoryRetry::test_a_legacy_row_without_memory_state_is_picked_up
FAILED packaging/test_recording_archive.py::MemoryRetry::test_it_rewrites_the_points_from_the_row
5 failed, 49 passed, 5 subtests passed in 10.54s
```

**这 5 个失败不是我造成的**（`_ingest_memory` 相关，我没碰记忆链路）。做了 A/B 验证：
把改前快照 `before/packaging__recording_upload.py` 临时覆盖回去重跑同一文件 →
**同样 5 failed**（`5 failed, 21 passed`）；随后按 md5 恢复我的版本（前后 md5 一致
`3144cb10…32c8`），工作树无残留。`gate` / `recovery` / `whitelist` 三个文件全绿。

### 4.4 过程中被测试逼出来的一个真 bug

第一版跑出了一个我不会想到的洞：`_expire_due_for_device()` 往下传的是**合成字典**
`{"state": "uploading", "expires_at": 0.0}`，于是"被接管的旧行"在过期扫描眼里仍拥有自己的目录，
接管 72 小时后会把新设备号正在用的音频删掉（用例 5 直接抓到 `FileNotFoundError`）。
已修：改传整行，并加 `_dir_belongs_to_another_row()` 兜底（即便 caller 递下来的行长什么样，
只要还有活着的行指向这份目录就不许清）。

---

## 5. 遗留风险

1. **网关目前不传 `owner`（最需要注意的一条）**。`watch_gateway._watch_recording()`
   仍只调 `store.create(device_id, body)`，所以生产上所有设备号都落进"同一个默认主体"，
   接管门槛实际只剩 manifest 逐项相等。这在**当前单 owner 部署（Sir 一台网关门）**下正是
   我们想要的修复效果，但严格说不是"账号级"隔离。收紧办法（不属于本次点名的文件，留给后续）：
   在网关里把令牌主体（如 `device.account` / htpasswd 用户名）作为 `create(..., owner=…)` 传进来，
   同时把开关挂进 `capabilities.py`（`recording_adoption_v1`，默认 on、关掉 404
   `capability_disabled`）—— 这次因为 S3 正在改 `watch_gateway.py`、且任务书只点名了
   `recording_upload.py`，我没有碰网关；能力开关本次用模块级 env 开关顶上。
2. **"同 recording_id 不同 manifest → 409"比改动前更严了一点**：改动前，另一台设备号拿同一个 id
   会安静地另开一单（互不知情）；现在会明确 409。这是任务书要求（"依旧 409，且旧行完好"），
   且只在"同一条 recording_id 已被别的设备号占用且还活着"时触发，老客户端正常路径不受影响。
3. **接管豁免了夜间配额**：接管不写新字节，所以跳过 `_guard_new_session`。理论上一个知道
   `recording_id` + 整份 `total_sha256` 的设备号可以反复接管（等价于它已经拥有这份音频），
   不会放大磁盘占用；但"每秒夜配额"的名义统计里这条录音只记在第一个设备号名下。
4. **`_adoption_candidate()` 是一次 `recording_id` 全表扫描**（没有单列索引，PK 是
   `(device, recording_id)`），只在 create 且本设备号没有行时才跑；录像表规模（几百行）下无影响，
   真上量再加索引 `(recording_id)` 即可。
5. **`owner` 为 NULL 的历史行**（改动前建的孤儿行）与匿名请求视为同一主体，可被接管 ——
   这是为了让"生产上那场卡住的 15.6 分钟录音"能被新设备号救回来；如果日后要求历史行也必须
   严格同账号，需要一次回填（`UPDATE recordings SET owner=… WHERE owner IS NULL`）。
6. **未新增错误码**，`code` 字段沿用 `recording_conflict` / `upload_expired` /
   `recording_unavailable`，所以客户端不需要新的码表；代价是"跨 owner 被拒"和"manifest 不一致"
   在客户端看来是同一个错误码（服务端日志/DB 里可区分）。
7. **ruff**：两个文件的新增代码沿用该文件既有的 `%` 格式化写法，UP031 从 43→45 / 106→109
   （仓库里本来就有 149 处同类告警，风格一致优先）。E/F/B 类无新增告警。
