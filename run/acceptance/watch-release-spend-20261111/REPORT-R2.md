# REPORT-R2 — spend_v1 红队返工（12 high + 2 medium，共 14 条）

Worktree: `worktrees/watch-release-spend-20261111`（分支 `release/spend-v1`，基线 HEAD `2109f964`）
改动文件（仅此两个）：`packaging/spend_ledger.py`、`packaging/test_spend_ledger.py`。
`packaging/watch_gateway.py` 未动一行（主脑已接线）。未部署、未重启、未碰 `data*`、未 push。
意见源：任务给定的 FINDINGS-R2.json 摘要（14 条；该文件未出现在本 worktree/仓库中，主脑已核，
按消息逐条执行；其中「证据」2 条按第 11 条处置——即本节回执）。

回执目录：`run/acceptance/watch-release-spend-20261111/red-r2/`
（`baseline-junit.xml` = 基线 HEAD 四套件全绿；`prefix-fail-junit.xml` + `prefix-failures.txt` =
**修前失败输出**（HEAD 源码 + 本次新测试，42 例按各自缺陷红灯）；`candidate-junit.xml` = 修复后四套件全绿）。

命令（与回执一致，三跑同一解释器同一参数）：

```
cd packaging && /Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python -m pytest \
  -q --junitxml=<R>/<n>.junit.xml <files>
# baseline / candidate： test_spend_ledger.py test_spend_gate.py test_watch_gateway.py test_watch_capabilities.py
# prefix-fail：          test_spend_ledger.py
```

| run | exit | 结果 |
|---|---|---|
| baseline（HEAD 2109f964） | 0 | 157 passed, 1 skipped, 34 subtests passed |
| prefix-fail（HEAD 源码 + 新测试） | 1 | **42 failed**, 84 passed, 21 subtests passed（每例因它钉住的缺陷失败） |
| candidate（修复后） | 0 | 178 passed, 1 skipped, 61 subtests passed |

junit sha256：
- baseline `ffbf91d4d780b991ccc88b4249f166b1b033b02667ac17320c747f727bf69441`
- prefix-fail `d80b97b89efe8522c9b590aff3fc483e03ad1880b4da24af71032cf4098c5d2b`
- candidate `88b443b514a292050c7305a6dfc63aa19f93f9cd0699c3ff0b0c80353418ef6b`

逐用例差集（baseline vs candidate，junit 用例 id）：**候选侧新增失败 = 0**（共同用例状态变化 = 0）；
新增用例 24；移除用例 3（改名/改写，见下）。junit 计数：baseline 192 用例（0 failed / 1 skipped，
subtests 单列）→ candidate 240 用例（0 failed / 1 skipped）。

新增 24 例：
`SpendApproveBudgetRace::test_concurrent_approvals_cannot_both_reserve_the_balance`、
`SpendAttemptLease::test_approval_commit_is_always_accompanied_by_an_attempt`、
`SpendAttemptLease::test_executor_backed_attempt_carries_a_lease`、
`SpendAttemptLease::test_replay_without_attempt_row_keeps_the_receipt`、
`SpendBudgetFileHardening::test_budget_mode_must_be_exactly_0600`、
`SpendBudgetFileHardening::test_hardlinked_budget_file_fails_closed`、
`SpendCertCriticalExtensions::test_nameconstraints_certificate_is_rejected`、
`SpendCertCriticalExtensions::test_noncritical_unknown_extensions_still_accepted`、
`SpendCertCriticalExtensions::test_unknown_critical_extension_on_intermediate_is_rejected`、
`SpendCertCriticalExtensions::test_unknown_critical_extension_on_leaf_is_rejected`、
`SpendCertCriticalExtensions::test_unparsable_critical_extension_is_rejected`、
`SpendFloatCanonicalization::test_non_integer_numbers_are_rejected`、
`SpendFloatRejection::test_decision_with_float_revision_is_invalid_request`、
`SpendLedgerCursorTypes::test_cursor_field_types_are_validated`、
`SpendLedgerCursorTypes::test_cursor_must_be_a_json_object`、
`SpendNoProcessUmask::test_files_are_0600_under_a_permissive_umask`、
`SpendNoProcessUmask::test_store_never_touches_the_process_umask`、
`SpendPayeeBinding::test_account_hint_swap_breaks_approval`、
`SpendPayeeBinding::test_name_swap_breaks_approval`、
`SpendPayeeBinding::test_payload_binds_the_whole_payee`、
`SpendPayeeBinding::test_platform_swap_breaks_approval`、
`SpendR3ExecutionWindow::test_attempt_insert_failure_rolls_back_the_whole_approval`（改写）、
`SpendR3ExecutionWindow::test_crash_after_payment_reconciles_only_after_lease_expiry`（改写）、
`SpendSecureFileOrder::test_chmod_never_follows_a_symlinked_sidecar`。

移除 3 例（均为改名/语义更新，非删覆盖）：
`JcsCanonicalization::test_es6_double_samples`（浮点格式化随拒绝策略移除）、
`SpendR3ExecutionWindow::test_crash_after_payment_reconciles_on_replay`（→
`…_only_after_lease_expiry`）、
`SpendR3ExecutionWindow::test_crash_before_payment_leaves_retryable_reservation`（→
`test_attempt_insert_failure_rolls_back_the_whole_approval`）。

修前失败（prefix-fail 42 例，含 subtest）按意见分组：
#1 `SpendFloatCanonicalization`/`SpendFloatRejection`/`SpendApprove::test_challenge_payload_matches_contract`；
#2 `SpendSecureFileOrder` + `SpendR3SecureFiles` 两例（fchmod 改造）；
#3 `SpendNoProcessUmask::test_store_never_touches_the_process_umask`；
#4 `SpendCertCriticalExtensions` 三例；
#5 `SpendBudgetFileHardening` 两例；
#6 `SpendLedgerCursorTypes` 两例（15+ subtest）；
#7 `SpendPayeeBinding` 四例；
#8 `SpendApproveBudgetRace`；
#9/10 `SpendAttemptLease` 两例 + `SpendR3ExecutionWindow` 两例（改写）。

## 逐条改法（必修真缺陷 10 条）

1. **JCS 浮点序列化不符合 ECMAScript** — 采纳推荐方案「明确拒绝」：`_es6_double` 整体删除，
   `_jcs_write`/`_jcs_number` 只接受 `int`（±2^53 含边界），任何 `float`（含 56.0、1e21、2**-25）
   一律 `CanonicalizationError`；`decide()` 的幂等摘要构建处把该异常映射为 400 `invalid_request`
   （模块 docstring 写明理由：repr 的最短表示在「两个最短十进制等距」时与 ECMAScript
   Number::toString 选边不同，而签名载荷字段本来就全是整数/hash）。测试
   `SpendFloatCanonicalization::test_non_integer_numbers_are_rejected`（覆盖 2**-25 与 1e21
   及原 corpus 全部浮点值、嵌套位置）与 `SpendFloatRejection::test_decision_with_float_revision_is_invalid_request`
   （decision body revision=1.0 → 400 invalid_request）。官方 corpus 的 'values' 向量（纯浮点）
   从 `JCS_VECTORS` 移除并在注释说明去向，'structures' 的 56.0 改为 56（期望输出不变）。

2. **`_secure_files` 先 chmod 后 lstat** — 重写为「先打开、后校验、再 fchmod」：每个候选
   （db/-wal/-shm）`os.open(path, O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC)`（O_NOFOLLOW 使
   符号链接直接 ELOOP 拒绝，chmod 永远不再跟随链接；O_NONBLOCK 防被换成的 FIFO 挂住），
   `os.fstat` 校验（普通文件、属主 = 本进程 uid、nlink=1、无 group/other 位），通过后才
   `os.fchmod(fd, 0o600)`，fchmod 后再 fstat 复核；任一步失败 `_store_failed()`（关闭缓存连接）
   并 503 `spend_unavailable`。测试 `SpendSecureFileOrder::test_chmod_never_follows_a_symlinked_sidecar`
   （把 -wal 换成指向 0644 受害文件的符号链接：503 且**受害文件权限原样未动**——旧代码会把
   它 chmod 成 0600，此断言在修前失败）。`SpendR3SecureFiles` 两例改为 patch `os.fchmod`
   （chmod 失败仍 fail-closed；0644 + fchmod no-op 仅靠校验拦截）。

3. **进程级 umask 不可用** — `_Umask077` 类与全部 11 处 `with _Umask077():` 移除（逐块反缩进），
   与 health/recording 相同：`_open_store_dir()` 持有目录 fd（O_NOFOLLOW|O_DIRECTORY，0700），
   `_prepare_files()` 用 `os.open(name, O_RDWR|O_CREAT|O_EXCL|O_NOFOLLOW, 0o600, dir_fd=...)`
   预建 db/-wal/-shm（-journal 只检查不预建）；sqlite3.connect 前先持 db 的 O_NOFOLLOW fd 作
   参照对象，connect 后 `_require_same_object`（dev/inode 比对）+ 每个 sidecar `_verify_sidecar`，
   然后才打 WAL pragma。测试 `SpendNoProcessUmask::test_store_never_touches_the_process_umask`
   （patch `os.umask` 抛错，旧代码直接 503，修前失败）与 `…::test_files_are_0600_under_a_permissive_umask`
   （umask 0o022 下三个文件均 0600）。

4. **证书路径未处理未知关键扩展** — `_check_cert_path` 新增第一道循环：路径上（叶与所有 CA）
   任何 `critical=True` 且值不是 `BasicConstraints`/`KeyUsage` 的扩展一律拒绝（返回 False →
   403 `attestation_invalid`）；扩展连解码都失败（如畸形 NameConstraints）同样拒绝而非 503。
   NameConstraints 不做实现、遇到即拒（docstring 与本报告写明「不接受含 NameConstraints 的证书」）。
   非关键未知扩展（Apple nonce）照旧接受。测试 `SpendCertCriticalExtensions` 五例：
   leaf 未知关键扩展、intermediate 未知关键扩展、合法 NameConstraints（真实 x509.NameConstraints
   对象）、畸形关键扩展、非关键未知扩展仍接受（happy path）。

5. **budget.json 检查与读取分离** — `_budget_cap` 重写：`os.open(path, O_RDONLY|O_NOFOLLOW|
   O_NONBLOCK)` → `fstat` 校验（普通文件、属主、nlink=1、mode 恰为 0600）→ 从同一 fd
   `os.read` 全量（64 KiB 上限）→ 解析。不再出现 lstat 后按路径 `read_text` 的二次解析窗口。
   测试 `SpendBudgetFileHardening`：硬链接（nlink=2 → 503，旧代码 200，修前失败）与
   0400/0700/0640 均 503（旧代码只查 group/other 位，0400/0700 放行，修前失败）。

6. **ledger 游标 `i` 字段未校验类型** — `ledger_view` 的游标解码重写：先 `_b64url_decode` +
   `json.loads`（Unicode/Value/TypeError 全捕获），再对全部字段做类型/形状校验——必须恰为
   `{"a","i"}` 两键、`a`/`i` 均为 `str` 且 ASCII、`a` 长 20 且匹配
   `\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z`（created_at 的实际格式）、`i` 长 36 且匹配
   `SPEND_ID_RE`；任何不合 → 400 `invalid_request`，正则/SQL 绑定前不再可能收到非字符串。
   说明：意见原文写「`a` 数字」，但本存储的 `a` 实为 created_at 文本键（SQL 按文本比较），
   故按更严格的「定长时间戳文本」校验落地——比「数字」更强且与数据形状一致（见「未修项」）。
   测试 `SpendLedgerCursorTypes` 两例 20 个 subtest：`{"a":"x","i":1}`、`i` 为整数/None、
   `a` 为 int/float/None、多余键、缺键、尾随空格、非 ASCII、长度越界、`b"5"`/`[1,2]`/`"x"`/
   `true`/非 UTF-8 等（`{"a":"x","i":1}` 在旧代码触发 TypeError 冒出处理器，修前失败）。
   空串游标不在用例内：网关 `parse_qs` 丢弃空值，与「无游标」不可区分。

7. **签名载荷只绑 payee_name** — canonical payload 新增
   `payee_sha256 = sha256(NFC(name) + "\u001f" + NFC(platform) + "\u001f" + account_hint)`
   （`_payee_sha256()`，U+001F 分隔；`_clean_text` 已剥离控制符故无跨界碰撞；缺 hint 绑空串；
   存储字段已 NFC，再次 normalize 幂等），`payee_name` 保留（客户端展示）。challenge 与
   decision 校验都用它：`create_challenge` 把它写进 payload 与 challenges 表（新列 + 旧库
   ALTER 迁移），`_approve_checks` 将 challenge 行的 `payee_sha256` 与当前 requests 行重算值
   比对。测试 `SpendPayeeBinding`：payload 含预期 digest 且 b64 == JCS 规范化；**只改 platform
   或只改 account_hint**（challenge 之后 UPDATE requests 行）→ 403 `strong_auth_failed`、
   状态仍 pending、无预留（旧代码两例均 202 批准，修前失败）；改 name → 409
   `stale_revision_or_digest`（name 本就被摘要与 challenge 比对双重绑定，钉住不放行）。

8. **预算检查与预留不在同一事务** — `_approve_checks` 删除预算段，余额读取挪进 `decide()` 的
   `BEGIN IMMEDIATE` 事务内（消费 challenge、UPDATE requests 之前）：事务内重读 cap、重算
   月已花 + 已预占，超额即 409 `budget_insufficient` 并回滚（challenge 未消费、请求可重试）。
   测试 `SpendApproveBudgetRace::test_concurrent_approvals_cannot_both_reserve_the_balance`：
   两笔 30000（cap 50000），在 A 的强校验之后、写事务之前让 B 完整批准并提交——旧代码 A 仍
   202（总预留 60000 > cap，修前失败），新代码 A 409；断言 B reserved、A pending、
   预留恰 30000 / 余 20000。

9. **回放把 attempting 当崩溃** — `execution_attempts` 新列 `lease_until`（+旧库 ALTER 迁移）；
   有 executor 时批准事务写入 `now + 300s`（`ATTEMPT_LEASE_SECONDS`），无 executor 时为 NULL。
   `_reconcile_attempt` 重放规则：`attempting` 且 lease 未过期 → 视为仍在执行，**返回原回执、
   不改状态、不重跑**；lease 过期才转 charge_unknown（清 execution_pending、保留预占）；
   lease 为 NULL（批准时无 executor）→ 回执照旧。测试：
   `SpendR3ExecutionWindow::test_crash_after_payment_reconciles_only_after_lease_expiry`
   （改写为两阶段：租约期内回放仍 reserved/execution_pending、executor 不重跑；DB 置
   lease 过期后回放转 charge_unknown、预占保留、后续回放稳定）与
   `SpendAttemptLease::test_executor_backed_attempt_carries_a_lease`。

10. **批准提交与 attempt 写入之间的崩溃窗口** — `execution_attempts` 的 INSERT 移进批准的同一
    事务（写在 decisions INSERT 之后、COMMIT 之前）：批准成功必然伴随一条 attempt；`_execute`
    不再插 attempt，直接执行 executor 并结算（租约覆盖其崩溃窗口）。旧数据（无 attempt 行）重放
    按第 9 条规则处理并记日志：`_log_replay_without_attempt` 只向 stderr 输出 request_id 的
    sha256 前 16 hex（隐私边界不变，模块 docstring 已注明）。测试：
    `SpendAttemptLease::test_approval_commit_is_always_accompanied_by_an_attempt`
    （无 executor 批准后即有 attempt 行，status=attempting、lease NULL、request_id 正确；重放
    回执不变；旧代码无 executor 时不写 attempt，修前失败）、
    `SpendR3ExecutionWindow::test_attempt_insert_failure_rolls_back_the_whole_approval`
    （在 attempt INSERT 注入崩溃：整个批准回滚、请求仍 pending、原样重试 202 charged——旧代码
    此处批准已提交、重放停在 reserved，修前失败）、
    `SpendAttemptLease::test_replay_without_attempt_row_keeps_the_receipt`
    （删除 attempt 行模拟旧数据：回放回执不变、不重跑）。

## 未修项与理由

- **「证据」2 条（审查器读不到主机文件）** — 按第 11 条处置：本报告给出完整回执（命令、退出码、
  junit 路径与 sha256、逐用例差集、基线/候选两侧总数），回执文件随提交入库
  （`run/acceptance/watch-release-spend-20261111/red-r2/`）。
- **JCS 按 ECMAScript Number::toString 完整实现** — 不做，采纳意见推荐的「拒绝」路线（第 1 条）：
  签名载荷字段全为整数/hash，实现并钉住一套有争议选边的浮点格式化无收益、纯风险。
- **NameConstraints 完整实现** — 不做：策略为「含 NameConstraints 的证书一律拒绝」（第 4 条），
  docstring 与报告均已写明。
- **游标 `a` 按「数字」校验** — 按实际数据形状落地为更严格的「20 字符 UTC 时间戳文本」校验
  （第 6 条内说明）：存储以 ISO 文本为 created_at 键，SQL 按文本比较；若按数字校验反而放宽。
- **`_digest`（请求摘要）未加入 payee_sha256** — 有意：强绑定由签名载荷 + challenge 行比对
  承担（第 7 条）；摘要契约（CLIENT_REPLY §4.1）保持不变，避免客户端展示层联动。
- **迁移边界**：旧库升级后 60 秒内未消费的旧 challenge 会因 `payee_sha256` 迁移默认值不匹配而
  403（客户端重新取 challenge 即可）；执行路径无破坏。

## 提交

- Fix commit：`4f83c196`（代码 + 测试 + 回执；docs 提交随后）。branch `release/spend-v1`，基线 `2109f964`。
- `git status` 提交后干净；未 push。
