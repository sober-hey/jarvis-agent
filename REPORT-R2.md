# REPORT-R2 — recording_upload_v1 red-team rework (round 2)

Worktree: `worktrees/watch-release-recording-20261111`（branch `release/recording-v1`）
Baseline HEAD: `0101c447` · **Fix commit: `81e71cb6`**（`packaging/recording_upload.py` + `packaging/test_recording_upload.py`；`packaging/watch_gateway.py` 未动）
Findings source: `run/acceptance/watch-release-recording-20261111/FINDINGS-R2.json`（18 条）

Receipts: `run/acceptance/watch-release-recording-20261111/red-r2/`
(`base.*` = HEAD 代码+原测试全绿；`red.*` = HEAD 代码+最终测试，13 例按各自缺陷红灯；`cand.*` = 修复后四个套件全绿；
`test-summary.json` = 逐用例差集；`run.sh` = 复现命令)

命令（与回执一致）：
`cd packaging && LANG=en_US.UTF-8 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 /Volumes/…/code/.venv/bin/python -B -m pytest -q -p no:cacheprovider -rf --junitxml=<R>/<n>.junit.xml test_recording_upload.py test_recording_gate.py test_watch_gateway.py test_watch_capabilities.py`

| run | exit | 结果 |
|---|---|---|
| base | 0 | 143 passed, 1 skipped（修复前，无回归基底） |
| red  | 1 | **13 failed**, 64 passed（每例都因它钉住的缺陷失败） |
| cand | 0 | 152 passed, 1 skipped（9 条新测试 + 4 条改写的过期测试） |

junit sha256（前 16 hex）：base `733b0f0c2a6e48cd`、red `d898955a321fafb3`、cand `e3dc95ff656f03e4`。
逐用例差集（base vs cand，仅同 id 用例）：**候选独有失败 = 0**；新增用例 9（见 `test-summary.json`）。

## 逐条改法（必修真缺陷）

1. **CLI 输出上限是假的（product-1, high）** — `LarkCliBackend._call` 改为 `Popen` + 逐块读
   （`_read_capped_output(stream, cap)`，块 64 KiB）：累计超限立即 `kill()` 并按
   `lark_unconfirmed`→unknown 处理，超限字节直接丢弃不进内存（上限内存 = cap+一块）。
   超时改由 watchdog `threading.Timer` 在读流期间 kill。测试
   `test_r2_cli_output_cap_is_a_streaming_read_limit`：直读 10 MiB 流断言
   读到的字节 ≤ cap+一块、exceeded=True；替身 lark-cli（`exec python` 保留 pid）吐 10 MiB，
   断言子进程被杀（`os.kill(pid,0)` → ProcessLookupError）、job 落 unknown。
   红灯：`AssertionError: bounded streaming reader missing`。

2. **转录字段防护可被 Unicode 转义绕过（product-1, high）** — 保留原始字节三字面量快速路径
   （命中即整体丢弃→unknown）；新增解码路径 `_strip_transcript_fields`：`json.loads` 后递归
   检查所有解码后的键名与字符串值（`_carries_transcript_semantics`），命中即不放进内存对象
   （丢弃该字段），记 `backend.transcript_dropped=True`（只记事件，不留内容）。测试
   `test_r2_unicode_escaped_transcript_key_is_recognized`：`{"transcr\u0069pt": …}` 被识别
   （单测 + 端到端，断言 store 全目录无该文本、completed、transcript_dropped=True）。
   红灯：`AssertionError: decoded-key transcript guard missing`。

3. **连接缓存发布早于加权限成功（product-2, high）** — `_connect` 里 `self._conn = conn`
   移到 `_secure_files()` 成功之后；失败路径 close 并保持 `None`。测试
   `test_r2_failed_secure_files_leaves_cache_empty`：patch `os.fchmod` 失败 → 503 且
   `store._conn is None`；解除后下一请求 200。红灯：`Connection object is not None`。

4. **进程级 umask 不可用（product-2, high）** — 删除 `_Umask077`（含 `_locked_txn` 里的
   用法）；改为 health 模块同款：`_open_store_dir()`（O_NOFOLLOW|O_DIRECTORY 握目录 fd）
   + `_prepare_files(dir_fd)` 预建 db/-wal/-shm（`os.open(name, O_RDWR|O_CREAT|O_EXCL|
   O_NOFOLLOW, 0o600, dir_fd=...)`）再让 SQLite 打开；`_check_file` 改 dir_fd 相对检查。
   测试 `test_r2_store_files_never_depend_on_process_umask`：umask=0o000 且 spy `os.umask`
   断言零调用；db/-wal/-shm 均 0600。红灯：`Lists differ: [63, 0] != []`。

5. **exists() 有副作用（product-3/5, high）** — `exists()` 只 SELECT；`status()` /
   `transcription()` 不再调 `_expire_if_due`：GET 返回过期**视图**（state=uploading 且
   过期 → 回 expired，media_state=expired），库与磁盘零改动；到期处理只在
   create/PUT/complete/显式删除路径跑。测试
   `test_r2_get_on_overdue_recording_is_read_only`：分块文件哈希 + 库行快照逐字节不变。
   红灯：`FileNotFoundError …/chunks/…`（GET 把目录扫掉了）。4 条旧过期测试改为新语义
   （GET 只读、写路径扫除），同样在 red 里红灯（`'uploading' != 'expired'` 等）。

6. **封存后同索引异内容返回码错（product-4, high）** — put_chunk 两处 sealed 分支：同索引
   同摘要 → 200 重放；同索引异内容 → `409 chunk_conflict`；`recording_closed` 只留给
   “对已封存录音的新写入动作”（从未提交过的索引）。测试
   `test_r2_sealed_same_index_different_content_is_chunk_conflict`：completed 后同索引异内容
   chunk_conflict、同内容重放 200、摘要行不变；failed+部分分块场景验证新索引 recording_closed
   与盘上文件/摘要不变。红灯：`'recording_closed' != 'chunk_conflict'`。

7. **成功状态提交早于本地清理（product-6, high）** — 外部结果确认后先 `_purge_dir`，成功再
   `stage(state="completed")`；清理异常/False 只降级为 completed + `cleanup_pending=1`
   （新列，`ALTER TABLE` 增量迁移；status/transcription payload 透出），绝不改写
   external_state；`_job_update` 的 WHERE 增补 `state NOT IN (…,'completed')`，终态
   completed 不可被迟到的 worker 失败覆盖。测试
   `test_r2_cleanup_failure_keeps_completed_and_external_state`：purge 抛异常/返回 False 均
   completed+confirmed+cleanup_pending。红灯：`'unknown' != 'completed'`。

8. **复用 file_token 路径没置 `_external_stage`（product-6, high）** — `create_minutes` 调用
   前统一置 `self._external_stage = True`（含持久句柄重试路径），与首跑共用同一套 unknown
   归类。测试 `test_r2_resumed_handle_create_crash_is_unknown`：重试路径 create 崩溃 →
   unknown/processing_failed/external unknown，upload 0 次。红灯：`'failed' != 'unknown'`。

9. **轮询里 DELETE 不能停任务（product-7, medium）** — `_poll_minutes` 重写：每次 sleep
   之后、下一次外部调用**之前**重新查任务（`_job_still_active`）；返回 ready 时也先确认任务
   仍在；顺带把等待钳制在轮询截止时间内（product-7 的“截止时间未约束实际轮询”意见一并修复）。
   测试 `test_r2_delete_during_poll_sleep_stops_before_next_fetch`：poll sleep 期间 DELETE →
   之后零次额外 fetch（恰 1 次）、状态 deleted。红灯：`2 != 1 : ['upload','create','fetch','fetch']`。

## 文档化即可（未改架构）

- **SQLite 按路径打开、sidecar 描述符在 SQLite 使用前关闭（product-2, high，残余窗口）**：
  `sqlite3.connect` 只认路径。现有防线保留：握目录 fd 预建/校验全部 sidecar、db 的第二句柄
  跨 connect 保存并做 dev/inode 比对（`_require_same_object`）、schema 写前后各复查一次。
  残余窗口 = connect 期间路径被换且换回——只有**同用户本机进程**能在该窗口内完成替换并恢复，
  外部攻击者无法触达；维持 inode 比对方针不变（本轮仅把检查全部改为 dir_fd 相对，未引入
  硬链接计数等新承诺）。
- **ffmpeg 通过路径读取清单（product-6, high，残余窗口）**：清单本身用 dir_fd 写入、清单内
  为绝对路径且逐段 sha256 校验。残余窗口 = 清单写完后、ffmpeg 读取前目录被同用户本机进程
  替换——逐段哈希使替换后的内容必须与已提交摘要一致才会被装配，内容级替换会被
  total-hash/ftyp 校验拦下；路径级重定向的残余风险接受并记录于此。
- **“证据不足”类意见（product-3/-4/-7 的 evidence 条目，product-8 的 evidence 条目）**：
  以完整回执覆盖——命令、退出码（`base.exit=0`、`red.exit=1`、`cand.exit=0`）、junit 路径与
  sha256（见上）、逐用例差集（`test-summary.json`：候选独有失败 0）。修复前后同一条测试的
  红/绿对照即每条缺陷的直接证据。

## 未修项与理由

- **product-8（`watch_gateway.py`：chunk 索引 `int()` 溢出 + evidence 条目）**：任务明确
  禁止改动 `packaging/watch_gateway.py`（主脑已接线，改动会冲突）。`test_watch_gateway.py`
  已包含在 cand 全绿回执中；该文件未动一行（`git diff 0101c447..81e71cb6 -- packaging/watch_gateway.py` 为空）。
- 其余未列出的意见：FINDINGS 中 18 条全部处置完毕——9 条必修（已修）、2 条残余窗口
  （文档化）、4 条 evidence（回执覆盖）、2 条 watch_gateway（未修，理由如上）、1 条
  product-7 的轮询截止时间（随第 9 条一并修复，见上）。

## 收尾

- `git -c user.name="Hermes Worker" -c user.email="hermes-worker@localhost" commit`
  （fix commit `81e71cb6`，英文信息；本报告为随后的 docs commit）。
- `git status` 干净；未部署、未重启、未碰 `work/mac-local`/`data*`、未 push。
