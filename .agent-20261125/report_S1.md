# S1 报告：健康补传下限可下调（collection_not_before）

日期：2026-11-25
仓库：`/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（未 commit、未 reset、未 checkout；工作树里另一条线的既有改动一律没碰）
任务书：`.agent-20261125/brief_S1.md`

**注意（路径口径）**：任务书写的是 `packages/…`，仓库里实际目录是 `packaging/…`；行号（`:473-543` `_record` 的下限判定、
`:1096`/`:1261`/`:1702` 的 `upload_owner_state`）与 `packaging/health_upload.py` 完全对得上，所以改的就是它。

---

## 1. 改了哪些文件（行号）

### `packaging/health_upload.py`（唯一改动的工作文件；共 6 处）

| 行号 | 改动 |
|---|---|
| `63-71` | 模块 docstring 增加 “Collection floor (S1 / 2026-11-25)” 一段：说明下限为什么钉死、新函数做什么、审计落哪、status 多两个字段 |
| `289-302` | `HealthError` 增加**可选** `message: str | None = None` 关键字参数（默认 None，向后兼容）。`code` 仍是冻结的 ascii 词表，中文人话只放 `message`，**不进线上 body**（`{"error","code"}` 形状不变） |
| `595-613` | 新常量 `_OWNER_STATE_AUDIT_DDL`：`owner_state_audit` 表（`id, at, actor, reason, "before", "old", "new", epoch_before, epoch_after`）。用 `INTEGER PRIMARY KEY`（不用 AUTOINCREMENT，避免多建一张 `sqlite_sequence`） |
| `698-701` | `_SCHEMA` 尾部加入 `_OWNER_STATE_AUDIT_DDL`：老库下次打开（`_init_schema` 的 `CREATE TABLE IF NOT EXISTS`）自动补建 |
| `1358-1361` | `sync_status()` 返回值新增 `"collection_floor_adjustable": True` 与 `"backfill_hint"`（一句中文） |
| `1919-1986` | `HealthUpload.lower_collection_not_before(*, before, reason, actor)`：真正干活的方法（锁 + `BEGIN IMMEDIATE` + 审计行，见 §3） |
| `1989-2006` | `MAX_FLOOR_NOTE_BYTES = 200`、`_floor_note()`：actor / reason 非空 + 可编码 + 长度上限，否则 400 |
| `2010-2026` | `_store_for_root()`：`root` 可以是 `HealthUpload` 实例 / 数据库路径 / 状态目录（按网关布局拼 `<root>/health/health_upload.sqlite3`），路径仍走 `resolve_db_path()` |
| `2029-2061` | **新公开函数** `lower_collection_not_before(root, *, before, reason, actor) -> dict`（模块级、带完整 docstring、署名 `S1 / 2026-11-25`），薄壳转调上面的方法 |

### `packaging/test_health_upload.py`（点名的测试文件；2 处，都是因为新契约必须登记）

| 行号 | 改动 |
|---|---|
| `203-217` | `test_sync_status_first_call_fields` 的 **精确键集合** 断言里加 `collection_floor_adjustable` / `backfill_hint`（注释说明：纯增量，老客户端忽略未知字段） |
| `278-291` | `test_upload_receipt_and_conservation` 的 **表名精确集合** 断言里加 `owner_state_audit`（注释说明：任务书点名的表名、不是 senses 拥有的名字，不可能遮蔽 hub 表） |

> 这两条都是“既有不变式现在多了合法的一条”，断言本身**没有放宽**（仍是精确集合相等），没有删任何断言、没有加白名单式过滤。

### `packaging/test_health_backfill.py`（**新建**，任务书允许）

7 个用例，见 §4。新建而不写进 `test_health_upload.py` 的理由：那个文件的文件头明写
“never imports health_upload, so it also runs against a baseline watch_gateway.py”——新函数不走 HTTP 路由（`watch_gateway.py` 不在点名范围，没有加路由），必须直接调模块，写进去会破坏那条不变式。

其余文件（`scripts/healthcheck.py`、`packaging/tool_health.py`、`packaging/test_health_upload_sleep.py` …）是另一条线本来就脏的，mtime 都在我开工之前，我没碰。

---

## 2. 新增 / 修改的对外契约

### 2.1 新公开函数

```python
health_upload.lower_collection_not_before(
    root, *, before: str, reason: str, actor: str) -> dict
```

* `root`：`HealthUpload` 实例、数据库路径、或状态目录（目录 → `<root>/health/health_upload.sqlite3`）。
* `before`：带时区的 RFC3339 过去时刻。
  * 未来（> 现在）→ `HealthError(400, "collection_floor_in_future")`，中文 message「新的采集下限是未来时间，只能把补传下限调到过去」；
  * 解析不了（含没有时区）→ `HealthError(400, "invalid_request")`。
* **只降不升**：新值 ≥ 旧值 → 不写任何东西，返回 `{"changed": false, "collection_not_before": <旧值>, "data_epoch": <旧 epoch>}`。
* 真下调 → 同一事务里：`UPDATE upload_owner_state SET epoch=epoch+1, collection_not_before=?`、写一条 `owner_state_audit`，
  返回 `{"changed": true, "collection_not_before": "<新值，毫秒 Z>", "data_epoch": <epoch+1>}`。
* `actor` / `reason`：非空、UTF-8 ≤ 200 字节，否则 `HealthError(400, "invalid_request")`。
* 内部错误 → `HealthError(503, "health_unavailable")`（沿用模块既有写法，不吞、不漏内部信息）。
* 并发：进程内一把锁 + `BEGIN IMMEDIATE`；旧值在**写事务内**读，所以下限单调不增、`data_epoch` 只在真改时 +1。

### 2.2 `GET /v1/health/sync-status` 新增两个字段（纯增量）

```json
"collection_floor_adjustable": true,
"backfill_hint": "采集下限可以往下调（只降不升），换手机或重装后更早的健康历史也能补传。"
```

老客户端按字段名解码、忽略未知字段，行为不变；网关原样透传（`watch_gateway._health_json(payload)`），未改网关。

### 2.3 新表 `owner_state_audit`（与 `upload_*` 同库，绝不写 `data/` 之外）

```sql
CREATE TABLE owner_state_audit (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,        -- 写入时刻，秒级 Z
  actor TEXT NOT NULL,     -- 谁改的
  reason TEXT NOT NULL,    -- 为什么改
  "before" TEXT NOT NULL,  -- 请求里给的下限
  "old" TEXT NOT NULL,     -- 改前下限
  "new" TEXT NOT NULL,     -- 改后下限（= "before" 的毫秒规范化）
  epoch_before INTEGER NOT NULL,
  epoch_after INTEGER NOT NULL
)
```

只降不升的请求不写审计行（没改就没什么可记）；审计行与 UPDATE 同事务提交/回滚，不存在“改了但没记账”。

### 2.4 未改动的契约

`POST /v1/health/records` 校验逻辑**一行没改**（`before_collection_epoch` 仍在，只是下限值本身可以变）；
`DELETE /v1/health/records`、错误 body 形状 `{"error","code"}`、`limits`、`supported_types_version` 全部原样。

---

## 3. 实现要点（为什么这么写）

* **原子性**：沿用模块既有写法——`with self._lock:` + `conn.execute("BEGIN IMMEDIATE")` + `_rollback` on `BaseException`。
  旧值、未来时间判定、`changed` 判定、UPDATE、审计 INSERT 全在一个写事务里；`epoch` 用事务内读到的值 `+1`，不用事务外的读。
* **为什么 epoch+1**：`data_epoch` 是客户端对账依据，下限变了必须让客户端重取 sync-status。老客户端最多吃一次既有的
  `409 data_epoch_mismatch`（测试里专门断言了这条 409），随后按既有约定重新对账再补传。
* **未来时间先判**：未来时刻同时 ≥ 旧值，若后判就会被当成“没变化”静悄悄放过，所以先在事务内判未来。
* **审计表在同一事务里 `CREATE TABLE IF NOT EXISTS` 一次**：老库/旧版本建的库也保证审计不会漏记（DDL 同时挂在 `_SCHEMA`）。

---

## 4. 测试

新建 `packaging/test_health_backfill.py`（7 个用例，`unittest.TestCase`，风格照抄 `test_health_upload.py` 的 helper
写法；直接驱动 `sync_status()` / `upload()`，即网关替客户端调的那两个入口）：

1. `test_record_before_old_floor_lands_only_after_lowering` — 同一条 `start` 早于旧下限的记录：下调前 `rejected:
   [{"index":0,"code":"before_collection_epoch"}]`、`upload_records` 0 行；下调后（epoch 2）同一批 `accepted: 1`、
   `upload_records` 有行。中间还断言：用旧 epoch 传 → `409 data_epoch_mismatch`（老客户端向后兼容路径）。
   同时断言 `sync_status` 的 `collection_floor_adjustable` / `backfill_hint` / 新下限 / 新 epoch。
2. `test_floor_only_moves_down` — 传更晚的时间 → `changed: false`、值不变、epoch 不变；同值重传 → `changed: false`；
   审计表只有 1 行（没改不记账）。
3. `test_future_floor_is_refused` — 未来时间 → `400 collection_floor_in_future`（中文 message 含「未来」），
   且下限/epoch 未变、审计 0 行；无时区时间串 → `400 invalid_request`。
4. `test_concurrent_lowers_same_target_change_once` — 两个 store（**两条连接**，进程内锁只能串行其中一条）并发下调到
   同一目标：恰好 1 次 `changed: true`，返回值下限一致，`data_epoch == 2`（只加一次不多算），审计 1 行。
5. `test_concurrent_lowers_keep_the_floor_monotonic` — 并发下调到两个不同过去时刻：最终值 = 更早那个（不回弹），
   `data_epoch == 1 + 真改动次数`，审计行数 == 真改动次数。
6. `test_state_directory_root_resolves_to_the_same_store` — `root` 传状态目录 → 落在同一个库，不新开库。
7. `test_audit_row_records_who_why_and_what` — 审计行逐字段核对（`at` 秒级 Z、`actor`、`reason`、`"before"`、
   `"old"`=旧下限、`"new"`=返回值、`epoch_before/after` = 1/2）。

### 原始输出（末 20 行）

`packaging/test_health_backfill.py`（log：`.agent-20261125/logs/S1_backfill.log`）：

```
.......                                                                  [100%]
7 passed in 0.37s
```

`packaging/test_health_upload.py`（点名的既有契约测试，log：`.agent-20261125/logs/S1_upload.log`）：

```
...................................                                      [100%]
35 passed in 19.05s
```

健康相关全套回归（`test_health_upload` + `test_health_backfill` + `test_health_fuse` + `test_health_fuse_hub` +
`test_health_upload_sleep` + `test_health_upload_r2` + `test_health_isolation` + `test_health_store_target`，
log：`.agent-20261125/logs/S1_full.log`）：

```
................................................................................................                 [100%]
96 passed, 32 subtests passed in 59.51s
```

并发用例稳定性：`test_health_backfill.py` 连跑 3 次全绿（`logs/S1_backfill_1..3.log`，当时 6 个用例，各
`6 passed`）；补上第 7 个用例（状态目录形态）后重跑 `7 passed`，并已包含在上面 96 passed 的全套回归里。
命令与任务书一致（后台跑、`-q --no-header -p no:cacheprovider`、输出重定向到 `logs/`）。

---

## 5. 遗留风险

1. **（最重要）epoch+1 不迁移老记录，睡眠「同一夜」重建会缩水。**
   `upload_records` 的主键含 `epoch`，下调后老记录仍留在旧 epoch：`accepted_records` 只数当前 epoch（客户端看到 0、
   会重新对账），而 `_project_sleep_night()` 是 `WHERE epoch=<当前>` 整夜重算并 `ON CONFLICT(day) DO UPDATE`
   覆盖 —— 所以一次下调之后再上传覆盖某夜的睡眠批次，**该夜会用新 epoch 的记录重建，旧 epoch 的贡献从 `sleep` 表里消失**。
   `points`/`daily` 不受影响（按 `(metric, ts, source)` INSERT OR REPLACE，天然幂等）。
   这是任务书要求“epoch 加 1”的直接后果（删除路径同样涨 epoch，但它会把记录全删掉，没有“新旧并存”问题）。
   如果评审希望保留记录连续性，最小补法是在同一个事务里补一句
   `UPDATE upload_records SET epoch=? WHERE owner=? AND epoch=?`（以及设备游标随之作废即可，游标本来就按 epoch 判丢），
   本次**没有**擅自做这步数据改写，因为任务书没点名，且它改变了“下调不动记录”的语义。请评审裁决。
2. **`owner_state_audit` 没有 `upload_` 前缀**（任务书点名如此）。它不是 senses 拥有的名字
   （batches/events/findings/sleep/points/daily），不会遮蔽 hub 表；但确实与模块 docstring 里“本 store 的表都带
   `upload_` 前缀”的约定不一致。要统一的话改名为 `upload_owner_state_audit` 即可（一行 DDL + 一处 INSERT + 测试里的表名）。
3. **`root` 传目录时有隐含布局假设**：目录形态按网关的 `<state>/health/health_upload.sqlite3` 解析。若别的调用方
   目录布局不同，应传库路径或 `HealthUpload` 实例。已在 docstring 写明。
4. **未来时间判定无时钟余量**：只要 `before > now` 就拒（不给 5 分钟 skew）。合法性请求都是“过去的时刻”，
   这个严格口径是有意的；若将来客户端拿“本机现在”当下限，需要放宽成 `now + FUTURE_SKEW_SECONDS`。
5. **没有 HTTP 入口**：新函数目前只有 Python 入口（`watch_gateway.py` 不在点名文件里，没加路由）。要在客户端侧
   “一键补传”得再加一条受能力开关/鉴权保护的管理路由——那是另一个任务。
6. `HealthError` 多了可选 `message` 参数：调用方若按位置传第 5 个参数（原为 `headers`）不受影响（新参数在最后），
   但 `_health_call` 只透传 `status/code/retry_after/headers`，所以中文 message 目前只到日志/调用方，不上线。