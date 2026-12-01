# REPORT-R3 — recording_upload_v1 red-team rework (round 3)

Worktree: `worktrees/watch-release-recording-20261111`（branch `release/recording-v1`）
Baseline HEAD: `a5764698` · **Fix commit: `1a463fdb`**（`packaging/recording_upload.py` + `packaging/test_recording_upload.py`；`packaging/watch_gateway.py` 未动一行）
Findings source: `run/acceptance/watch-release-recording-20261111/FINDINGS-R3.json`（12 条 = 8 high + 4 medium）

Receipts: `run/acceptance/watch-release-recording-20261111/red-r3/`
（`base.*` = HEAD a5764698 代码+原测试全绿；`red.*` = HEAD 代码+最终测试，8 例按各自缺陷红灯；
`cand.*` = 修复后四个套件全绿；`test-summary.json` = 逐用例差集；`run.sh` = 复现命令）

命令（与回执一致，三跑相同解释器与参数）：
`cd packaging && LANG=en_US.UTF-8 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 /Volumes/…/code/.venv/bin/python -B -m pytest -q -p no:cacheprovider -rf --junitxml=<R>/<n>.junit.xml <files>`
（base/cand：`test_recording_upload.py test_recording_gate.py test_watch_gateway.py test_watch_capabilities.py`；red：仅 `test_recording_upload.py`）

| run | exit | 结果 |
|---|---|---|
| base | 0 | 152 passed, 1 skipped, 15 subtests passed（修复前，无回归基底） |
| red  | 1 | **8 failed**, 77 passed（每例都因它钉住的缺陷失败，见下） |
| cand | 0 | 160 passed, 1 skipped, 15 subtests passed（8 条新测试） |

junit sha256：base `4965018db11880ed3e707f4ea4548260ddd87658666aac25c4f9510de50d358b`、
red `458f98fe414bbe63c5f9913d27eba349e6cbf61ee24b7f6e62f8ec9bee90db4f`、
cand `5b8201bf599536daf0ec47fbc649b8c7cbfcf185f5ea0899c5bd6ce85f912c04`。

逐用例差集（`test-summary.json`，仅同 id 用例）：基线失败集 = ∅，候选失败集 = ∅，
**候选独有失败 = 0**；候选新增用例 8（`test-summary.json: new_cases_in_candidate`），
`red` 的 8 个失败恰为这 8 个新用例（`red_failures_are_all_new_cases = true`）。两侧总数：
base 153 junit 用例（152 passed + 1 skipped），cand 161（160 + 1）；唯一 skip 两侧同 id
（`test_25b_internal_socket_allows_configured_uid`，环境性，与本模块无关）。
审查器读不到主机文件是其限制——本报告与 `red-r3/` 提供的是可独立复核的执行回执，
不是自报汇总。

## 逐条改法（必修 7 条真缺陷）

1. **transcript 防护漏列表里的字符串（product-1, high）** — `_strip_transcript_fields`
   增加顶层 `str` 分支（命中 → `(None, True)`），并在 list 分支对**字符串元素**直接做
   `_carries_transcript_semantics` 判断：命中元素从列表中删除、`dropped=True` 向外传播
   （FINDINGS 的 fix 原文允许“删除元素或拒绝整个响应”，取删除元素；dict 直接字符串值仍整字段丢弃，
   r2 语义不变）。测试 `test_transcript_guard_checks_strings_inside_lists`：顶层字符串 /
   list / 嵌套 dict / list of dict 四形 + 端到端（假 lark-cli 的 `key_points` 里藏
   `"full transcript follows"` → completed、`transcript_dropped=True`、全目录无该文本）。
   红灯：`AssertionError: False is not true : top-level transcript string not dropped`。

2. **RFC3339 偏移分钟没校验（product-1, high）** — `parse_rfc3339` 在 `fromisoformat`
   之前显式校验偏移（`abs(小时) ≤ 23` 且 `分钟 ≤ 59`），越界返回 `None`（调用点现有码：
   create → 400 `invalid_request`）。实测 `fromisoformat("…+01:60")` 确实归一化为
   +02:00、`+00:99` → +01:39，本条为真。测试
   `test_rfc3339_offset_ranges_are_validated`：`+01:60/+00:99/-01:60/+12:75/+24:00`
   拒绝；`+23:59/-23:59/+00:59/Z` 接受；HTTP 面上 `created_at=+01:60` → 400。
   红灯：`assertIsNone` 失败（`+01:60` 被接受）。

3. **CLI watchdog 在进程退出前被取消（product-2, high）** — `_call` 重写收尾：同一单调
   时钟 `deadline = time.monotonic() + timeout` 同时约束读与回收；`process.wait()` 改为
   **带剩余预算**的 `wait(timeout=max(deadline-now, 0.0))`，`TimeoutExpired` → kill +
   `wait()`（回收）→ `lark_unconfirmed`、`uncertain=True`；watchdog 只在**确认回收后**
   才 `cancel()`（覆盖子进程完整生命周期）。超读上限路径同样 kill→有界回收→unknown。
   测试 `test_cli_watchdog_bounds_reap_of_stdout_closing_child`：替身 lark-cli 输出答案后
   `exec sleep 60 1>&-`（关 stdout 继续跑），`_call(timeout=3)` 在 ~3s 内返回
   `lark_unconfirmed/uncertain`，且 `os.kill(pid,0)` → ProcessLookupError（已回收）。
   红灯：`AssertionError: MinutesBackendError not raised`（旧代码在 `wait()` 上停 60s
   后按 rc=0 当成功返回）。

4. **分块落盘不在事务里（product-5, high）** — put_chunk 持久化段重排：临时文件仍
   `O_CREAT|O_EXCL|O_NOFOLLOW 0600`（dir_fd 相对）独占写；**同索引检查、`os.replace`
   发布、digest INSERT 全部移入同一个 `BEGIN IMMEDIATE` 事务**（写锁跨进程）：竞态实例
   要么看到已提交行（同摘要 → 200 幂等重放，事务 ROLLBACK 后返回；异内容 → 409
   `chunk_conflict`，临时文件删除、已提交文件与摘要不动），要么严格晚于 COMMIT 才运行；
   成功只在 COMMIT 之后返回。测试 `test_cross_instance_concurrent_chunk_never_overwrites`：
   两个**独立** `RecordingUpload` 实例（各自锁/连接）并发写同索引不同内容（用第三个连接
   持写锁制造“双方都过了预检查”的确定性交错），断言恰好 [200, 409]、盘上文件与库内摘要
   均为胜者内容、败者无 `.chunk-*` 残留。红灯：`AssertionError: Lists differ:
   [200, 503] != [200, 409]`（旧代码后写者覆盖文件后 INSERT 撞唯一约束 → 503，且文件
   与摘要不一致——正是意见描述的缺陷）。

5. **completed + cleanup_pending 被报成 purged（product-6, medium）** —
   `_transcription_payload`：`completed/deleted` 且 `cleanup_pending=1` →
   `media_state="cleanup_pending"`（不再声称已清理，同应答两字段一致）；DELETE 流程的
   phase-3 UPDATE 增加 `cleanup_pending=0`（本地清理已验证才进入 `deleted`，保留其
   “已验证清理”语义）。测试
   `test_completed_cleanup_pending_reports_pending_media_state`：purge 失败 → completed +
   `cleanup_pending=true` + `media_state="cleanup_pending"`；随后 DELETE → deleted +
   `media_state="purged"` + `cleanup_pending=false`。红灯：`'purged' != 'cleanup_pending'`。

6. **单文件组装用 O_TRUNC（product-7, high）** — 新增 `_open_exclusive(dir_fd, name)`：
   `O_CREAT|O_EXCL|O_NOFOLLOW` 0600（dir_fd 相对），`FileExistsError`/`ELOOP` →
   `_AssemblyConflict`（worker 侧映射为**复用的现有 409 码** `recording_conflict`，
   state=failed；组装在 worker 中跑、无 HTTP 句柄，409 以 error_code 形式落地）。
   `_concat_files` 的 `media.m4a` 改用之，O_TRUNC 移除，绝不截断已有文件、绝不跟随链接。
   测试 `test_single_layout_assembly_refuses_existing_media_file`（预置同名文件 → 组装失败、
   原文件逐字节不变、backend 零调用）与
   `test_single_layout_assembly_refuses_symlinked_media_file`（预置符号链接 → 失败、
   链接目标未被写入）。红灯：`'completed' != 'failed'`（旧代码直接截断后组装成功）；
   symlink 例红灯 `'processing_failed' != 'recording_conflict'`。

7. **ffmpeg 输出路径与 `-y`（product-7, high）** — `_assemble_segments`：分段文件、
   concat 清单与最终 `media.m4a` 全部经 `_open_exclusive` 独占 0600 创建（含
   `media.m4a` 预建）；ffmpeg 通过 **`/dev/fd/N` + `pass_fds` 写入我们持有的已开描述符**，
   并显式指定输出格式 `-f ipod`——不再向 ffmpeg 传递任何输出**路径**，它无从截断/跟随/
   覆盖，文件权限自第一个字节起就是我们独占创建的 0600（与进程 umask 无关）。
   **关于 `-n` 的说明（重要）**：实测部署的 ffmpeg 9.0.1（FFMPEG_DEFAULT）对 `-n`
   拒绝**任何**已存在的输出目标——含普通路径、空文件、`/dev/fd/N` 与 `file:/dev/fd/N`
   （证据见下），因此“O_EXCL 预建 + `-n`”在该二进制上物理不可行（预建即存在，ffmpeg
   必拒绝，组装将 100% 失败）。故按 FINDINGS fix 原文（“先独占创建 0600 输出文件，
   再让 ffmpeg 写入受控的已打开描述符，并显式指定所需输出格式”）实现；argv 保留 `-y`，
   但其唯一作用是跳过 `/dev/fd/N` 目标“恒存在”的检查——描述符形式下没有任何输出路径可被
   `-y` 截断或覆盖。证据（可直接复跑，均为该 ffmpeg 二进制）：
   `ffmpeg … -n out.m4a`（预置空文件）→ `File 'out1.m4a' already exists. Exiting.`，文件
   保持 0 字节；`-f ipod /dev/fd/3`（预建 0600 fd）无 `-y` → `File '/dev/fd/3' already
   exists. Exiting.`；带 `-y -f ipod /dev/fd/3` → exit 0、19136 字节、头部 `ftypM4A`、
   `ffmpeg -i final.m4a -f null -` 解码通过、mode 仍 0600。注意该 build 拒写时退出码仍为
   0，故组装成功判定除 returncode 外依赖 `media.is_file()` + `_require_ftyp`（既有防线）。
   测试 `test_segments_assembly_refuses_existing_media_file`：预置同名 `media.m4a` →
   组装失败（`recording_conflict`）、原文件逐字节未变、分段中间产物已清理、backend 零调用。
   红灯：`'completed' != 'failed'`（旧 `-y <path>` 直接覆盖预置文件后成功）。
   正常路径由既有 `test_worker_segments_layout_assembles_one_m4a` 与
   `test_concat_manifest_escapes_quoted_paths`（含带引号/空格目录）在 cand 全绿覆盖。

## 证据类（4 条，未改代码，回执覆盖）

FINDINGS-R3.json 中 product-3 / product-5 / product-7 / product-8 的 evidence 条目
（12 条中编号 4、7、11、12）：以完整执行回执覆盖——

- 命令（见顶部，与 `red-r3/run.sh` 一致）、三跑退出码（base=0 / red=1 / cand=0）；
- junit 路径与 sha256（见上，`red-r3/{base,red,cand}.junit.xml`）；
- 逐用例差集（`red-r3/test-summary.json`）：基线与候选两侧各自总数（153 / 161 junit
  用例；152+1skip / 160+1skip）、候选独有失败 = 0、red 的 8 个失败 = 全部 8 个新用例；
- 每条缺陷的直接证据 = 同一新测试在 red（HEAD 代码）失败、在 cand（修复后）通过，
  失败原因逐条列在上文各条目“红灯”处（`red-r3/red.stdout` 全文在盘）。

## 未修项与理由

- 无代码未修项：FINDINGS 12 条全部处置——7 条必修（已修，见上）、4 条 evidence
  （回执覆盖）、其余 1 条（product-5 第二条 evidence）已含在上述 4 条中。
- `-n` 参数未采用的原因与实测证据见第 7 条（物理不可行；改用 FINDINGS fix 原文的
  描述符方案，其防覆盖/防跟随/权限目标全部达成并有测试钉住）。
- `packaging/watch_gateway.py` 未动一行（`git diff a5764698..1a463fdb -- packaging/watch_gateway.py` 为空）。

## 收尾

- 修复提交 `1a463fdb`（英文信息，`Hermes Worker <hermes-worker@localhost>`）；本报告为
  随后的 docs 提交。
- `git status` 干净；未部署、未重启、未碰 `work/mac-local`/`data*`、未 push。
