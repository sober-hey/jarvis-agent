# S3 报告：网关补齐 9 个客户端入口所需路由

日期：2026-11-25 · 分支 `feature/k3.1-control-plane` · **未 commit、未 reset、未 checkout、未碰 `data*/` `etc/` `bin/`、未改 `web_server.py`**
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`（3.12 / pytest 9.1）

---

## 1. 改了哪些文件（行号为改动后的行号）

### 1.1 `packaging/watch_gateway.py`（+696 / −5 行，对照 `.agent-20261125/before/packaging__watch_gateway.py`）

| 行 | 内容 |
|---|---|
| 5–28 | 模块 docstring 增补「网关本地存储」的**例外说明**（原来写的是"owns no business data - no memory"）；写明本地未接引擎 |
| 57 | `import contextlib` |
| 237–245 | 新 body 上限常量：`LIMIT_MEMORY` 16K、`LIMIT_MEMORY_DISCARD` 1K、`LIMIT_TASK_CREATE` 256K、`LIMIT_TASK_ACTION` 4K、`LIMIT_NOTIFY_PREFS` 8K、`LIMIT_NOTIFY_REGISTER` 8K、`LIMIT_PLAYBACK_RECEIPT` 8K（与上游 8192 对齐）、`LIMIT_HEALTH_BACKFILL` 4K |
| 251–266 | 记忆裁剪窗口 `MEMORY_DEFAULT_LIMIT=20 / MEMORY_MAX_LIMIT=200 / MEMORY_TEXT_CHARS=2000 / MEMORY_MAX_STORED=200 / MEMORY_KIND_RE`；通知默认值 `NOTIFICATION_DEFAULTS`、`NOTIFICATION_MAX_TOKENS=10`、`HHMM_RE` |
| 352–361 | `RATE_LIMITS` 新增 8 个桶：memories 60、memories_write 30、tasks_write 12、task_action 12、notification_prefs 60、notification_register 6、playback_receipts 60、health_backfill 6 |
| 376–379 | `TIMEOUTS` 新增 memories 15s、tasks_write 60s、playback_receipts 10s |
| 420–421 | `NEW_CODED_ERRORS` + `collection_floor_in_future`（S1 的错误码，随 health 家族一起带 `code` 字段） |
| 473–476 | `NEW_CODED_ERRORS` + `not_implemented`、`memory_not_found`、`local_store_unavailable` |
| 728 / 732–850 | `_mkstemp` 加 `prefix` 形参（向后兼容）；新增**网关本地 JSON 文档**：`_data_root()`、`_now_iso()`、`_document_lock()`（flock）、`_store_broken()`、`LocalDocument`（tmp+fsync+`os.replace` 原子写、读坏=503）、`_memories_document()/_notification_prefs_document()/_push_tokens_document()` |
| 1251–1264 | `CAPABILITY_FOR_BUCKET`：8 个新 bucket → 4 个开关（+ health_backfill 骑 `health_upload_v1`） |
| 1370–1395 | `ROUTES` 新增 11 条（见 §2） |
| 1405–1411 | `FORBIDDEN_EXCEPTIONS = {"/api/memories": "memories"}`：deny 名单原样保留，只点名放行这一条 |
| 1715–1740 | `Gateway.trim_memories()`：上游不认查询串，`limit/q` 在 200 后本地裁剪（照 `trim_timeline` 写法；无查询串时原样透传） |
| 1882–1883 | `Handler.do_PATCH` |
| 1921–1928 | `_dispatch` 里统一的能力闸门（鉴权之后、读 body 之前） |
| 1983–1997 | `_dispatch` 代理分支：记住 `memories_window`，查询串不下传 |
| 2021–2025 | deny 名单的点名例外（只有 `bucket=memories` 且路径恰好是 `/api/memories`） |
| 2036–2041 | `tasks_write` / `playback_receipts` 的请求体校验 + `Content-Type` 归一化成裸 `application/json` |
| 2062–2071 | 200 后裁剪记忆；`playback_receipts` 上游 404 → `{"ok":true,"recorded":false}` + 200 |
| 2107–2118 | `_local` 分派 4 个新本地 bucket（health_backfill 二次确认开关） |
| 2539–2542 | 新 handler 段落头 + `_json_bytes` / `_json_object` |
| 2564–2682 | `_memories_write()`（POST/PATCH/DELETE）、`_memory_fields()`、`_find_memory()` |
| 2684–2712 | `_task_action()`：只认 cancel/retry，如实 501 |
| 2716–2839 | `_notification_prefs()`（缺/脏值退回默认）、`_notifications()`（GET/PUT）、`_notification_register()`（去重、最多 10 条） |
| 2841–2895 | `_health_epoch_backfill()`：调 S1 的 `lower_collection_not_before`（交网关自己的 `HealthUpload` 实例，共用同一把锁），S1 缺席时如实 501，`HealthError.code` 透传、`message` 只进日志 |
| 3376–3407 | `_memories_params()`：只认 `limit`/`q`，重复键/非法值 400 |

### 1.2 `packaging/watch_capabilities.py`（+68 / −4）

> **与任务书的偏差（需你确认）**：任务书写的是"挂在 `capabilities.py` 既有机制下新增开关"，但 `packaging/capabilities.py` 是"可信感知/引用台账"模块，和网关开关毫无关系；网关真正的开关机制是 `watch_capabilities.py`（`watch_gateway` 里 `from watch_capabilities import Capabilities`）。我按**机制的实质**改在 `watch_capabilities.py`，没有动 `capabilities.py`。

| 行 | 内容 |
|---|---|
| 28–37 | docstring：把"只有 shortcuts_v1 缺配置时算 on"改写为 `DEFAULT_ON_WHEN_UNCONFIGURED` 集合的说明 |
| 68–76 | `CAPABILITY_CONTRACTS` 新增 `memories_v1: memories/1`、`notifications_v1: notifications/1`、`tasks_write_v1: tasks-write/1`、`playback_receipts_v1: playback-receipts/1` |
| 82–92 | `DEFAULT_ON_WHEN_UNCONFIGURED`（shortcuts_v1 + 上面 4 个） |
| 143–146 | 文件缺失时：默认开的集合仍为 on |
| 180–184 | 文件在但缺这个键时：按集合判定 on/off（显式 `off/retired` 或同文件任何非法条目仍然一律关，语义没放宽） |

### 1.3 `packaging/test_watch_gateway.py`（+499 / −12）

| 行 | 内容 |
|---|---|
| 11 / 23 | `import contextlib` / `import urllib.parse` |
| 197–203 | **`test_04` 的名单调整**：`/v1/memories` 现在是真路由，从"必须 404"的列表里换成 `/v1/memories/export`（deny 名单仍被钉住）；`/v1/../api/memories` 保留 |
| 1028–1079 | 新增辅助：`capabilities()`、`data_root()`（临时 `JARVIS_DATA_ROOT`）、`reset_rate_limits()`、`assert_413()`（裸 socket 只发头，避免大 body 在客户端侧撞写失败） |
| 1081 | `test_42` 记忆读：代理、查询串不下传、limit/q 本地裁剪、5xx 透传 |
| 1113 | `test_43` 记忆写：六字段形状、`storage/engine_synced/note`、落盘、PATCH/DELETE、校验不放宽 |
| 1162 | `test_44` 建任务：请求体原样转发、`Content-Type` 归一化、非对象 400、非 JSON 415、上游 5xx 透传 |
| 1188 | `test_45` 任务动作：cancel/retry 都 501 `not_implemented` + 中文 message，不打上游；非法动作 400 |
| 1206 | `test_46` 通知偏好：默认值、PUT 合并、落盘、校验矩阵 |
| 1246 | `test_47` 推送 token：去重、上限 10、校验矩阵 |
| 1280 | `test_48` 播报回执：代理 201、上游 404 → 幂等 `{"ok":true,"recorded":false}`（重复投递同结果）、5xx 不被改写成成功 |
| 1304 | `test_49` 健康补传下限：S1 缺席→501、S1 在→参数原样下发且返回原样回、`HealthError` 码透传且回包不含 `message`、参数校验矩阵 |
| 1379 | `test_50` 11 条新路由：无 Bearer 401（不打上游）、能力关→404 `capability_disabled`（含 health_backfill 骑 `health_upload_v1`）、删掉配置后默认可用 |
| 1420 | `test_51` 本地存储：6 个并发 PUT 全 200、落盘仍是完整 JSON、读回一致、坏文件 503 且坏文件原地不动 |
| 1456 | `test_52` 9 条写路由的 413（Content-Length 超限在读 body 前拒绝）+ GET 带 body 400 |

---

## 2. 新增 / 修改的对外契约

全部：Bearer 鉴权 + 每设备每分钟限流 + 能力开关（默认 on，关掉回 `404 {"error":"capability_disabled","code":"capability_disabled"}`）。错误一律中文人话（`data.message`），错误码保持既有 ascii 词表。

| 路由 | 行为 | bucket / 限流 / body 上限 | 开关 |
|---|---|---|---|
| `GET /v1/memories` | 代理上游 `GET /api/memories`，JSON 原样透传；带 `?limit=`/`?q=` 时**查询串不下传**，网关在 200 后本地裁剪（`limit` 1–200 默认 20，`q` ≤100 字，子串不区分大小写）；其它查询键/重复键 400 | memories / 60 / 无 body | `memories_v1` |
| `POST /v1/memories` | 网关本地创建一条：`{"memory":{"id":"mem-<16hex>","kind","text","created_at","updated_at","source"}}` + `"storage":"gateway_local","engine_synced":false,"note":"本地存储，未接引擎"` | memories_write / 30 / 16K | `memories_v1` |
| `PATCH /v1/memories/{mem-16hex}` | 局部改 `kind/text/source`，只动 `updated_at`；不认识 404 `memory_not_found` | 同上 | `memories_v1` |
| `DELETE /v1/memories/{mem-16hex}` | `{"deleted":"mem-…", ...同上说明}`；没有 body 也接受，`{}` 骨架也接受 | memories_write / 30 / 1K | `memories_v1` |
| `POST /v1/tasks` | 请求体**原样**转给上游 `POST /api/tasks`，上游状态码/回包透传（正常 201）；体必须是 JSON 对象（否则 400），`Content-Type` 归一化成裸 `application/json` | tasks_write / 12 / 256K | `tasks_write_v1` |
| `POST /v1/tasks/{t-12hex}/actions` | 只认 `{"action":"cancel"}`/`{"action":"retry"}`；上游没有动作端点 → **501** `{"error":"not_implemented","code":"not_implemented","task":…,"action":…,"message":"任务取消还没接到引擎：…这次请求没有改动任何任务。"}`；其它动作 400 | task_action / 12 / 4K | `tasks_write_v1` |
| `GET /v1/notifications/preferences` | `{"enabled":true,"quiet_hours":{"start":"22:00","end":"08:00"},"channels":{"bark":true,"inapp":true},"updated_at":null}`（未设置时 `updated_at` 为 null） | notification_prefs / 60 / 无 body | `notifications_v1` |
| `PUT /v1/notifications/preferences` | 局部更新（`enabled`/`quiet_hours`{start,end}/`channels`{bark,inapp}，`HH:MM` 24 小时制），返回合并后的整份；空改动/未知字段/类型错 400 | 同上 / 8K | `notifications_v1` |
| `POST /v1/notifications/register` | `{"token","platform"?}` → `{"ok":true,"count":N}`；同 token 去重、最多留 10 条（新的保留） | notification_register / 6 / 8K | `notifications_v1` |
| `POST /v1/voice/playback-receipts` | 代理上游 `POST /api/voice/playback`（体原样、2xx 回包透传）；**上游 404 → 200 `{"ok":true,"recorded":false}`**（幂等，重复投递同结果）；5xx 如实透传 | playback_receipts / 60 / 8K | `playback_receipts_v1` |
| `POST /v1/health/epoch-backfill` | body `{"before":ISO8601,"reason":"…"}`（≤4 KiB），调 S1 的 `health_upload.lower_collection_not_before(gateway.health, before=, reason=, actor=device_id)`，**返回原样**回客户端；S1 不在 → 501 `not_implemented`；`HealthError` 的 code/status 透传、中文 message 只进 stderr（health 契约 body 只有 error/code） | health_backfill / 6 / 4K | `health_upload_v1`（无独立开关） |

其它对外可见变化：
1. `GET /v1/capabilities` 的回包**新增 4 个键**（`memories_v1/notifications_v1/tasks_write_v1/playback_receipts_v1`，均带 `contract` 字段）。这是**加法**，老客户端忽略未知键即可；缺配置时它们 `state:"on"`。
2. `Handler` 现在响应 `PATCH`（此前 `PATCH` 一律 404）。
3. `forbidden` 名单仍然硬否 `/api/memories`，只对 `GET /v1/memories` 这一条点名放行（`/api/memories/<id>/correct` 等一个不放，`test_04` 钉住）。
4. 本地存储落点：`<JARVIS_DATA_ROOT>/watch-memories.json`、`watch-notification-prefs.json`、`watch-push-tokens.json`（缺省 `JARVIS_DATA_ROOT=/var/lib/jarvis/loop-data`，与 system-alerts 同一个 data root；0600、flock、tmp+replace）。

---

## 3. 测试原始输出

`packaging/test_watch_gateway.py`（`logs/S3_watch_gateway_final.log`，全文）：

```
..................................s.................................   [100%]
67 passed, 1 skipped, 2 subtests passed in 89.77s (0:01:29)
```

`packaging/test_route_wiring.py`（`logs/S3_route_wiring.log`，全文 —— 它遍历整张 `ROUTES`）：

```
...                                                                      [100%]
3 passed in 10.10s
```

**回归：`packaging/test_watch_capabilities.py` 是红的，但与本次改动无关（改动前就红）**：

```
FAILED packaging/test_watch_capabilities.py::CapabilitiesCase::test_reply_matches_contract
FAILED packaging/test_watch_capabilities.py::CapabilitiesCase::test_unknown_capability_names_are_ignored
SUBFAILED(label='bad json'/'capabilities not a dict'/'future schema'/'entry not a dict'/'entry is null'/'unknown state'/'wrong state type'/'wrong devices type') … test_broken_file_fails_safe
10 failed, 15 passed in 17.87s
```

证据：该文件把开关名单写死为 `CAPABILITY_KEYS = [..., "shortcuts_v1"]`（不含 `track_upload_v1`）。用脚本把 `watch_capabilities` 的开关集合在内存里**还原成 S3 之前**再跑同一个文件，结果**逐条相同**：`10 failed, 15 passed`，差异元素仍是 `track_upload_v1`
（脚本：临时 `/tmp/s3_pre_s3_check.py`，未入库）。也就是说：`track_upload_v1`（2026-11-23 那次）加进 `CAPABILITY_CONTRACTS` 时没有同步这份测试，它已经红了一轮；我的 4 个新名字只是让同一条断言多 4 个元素。**我没有改这个文件**（不在任务书点名内）。

---

## 4. 遗留风险 / 需要你拍板的点

1. **记忆是两套存储（任务书要求如此，但语义上要认下）**：`GET /v1/memories` 读的是引擎 `memory.db`（`product_memory.MemoryStore`），`POST/PATCH/DELETE` 写的是网关本地 `watch-memories.json`。因此客户端建/改/删的记忆**不会**出现在清单里，也不会进引擎、不会进对话召回。回包里已用 `storage/engine_synced/note` 明示，模块 docstring 也写清了；但产品上这是"能写但看不见"，需要你决定后续是否让 `GET` 合并本地条目或由 S4 把写入口接进引擎。
2. **`/v1/capabilities` 回包长了 4 个键**：客户端按 `CLIENT_REPLY_20261111 §1` 解码，纯加法应该安全，但没有客户端侧验证过；`docs/contracts/CLIENT_REPLY_20261111.md` 我没有改（不在点名文件内），文档与实现现在有 4 个键的差。
3. **`health/epoch-backfill` 骑 `health_upload_v1`**：任务书没给它开关。我按"关掉健康上传就谈不上调上传下限"的口径挂在 `health_upload_v1` 下。若生产 `capabilities.json` 里 `health_upload_v1` 是 off/缺省，这条路由会 404（缺省即 off，与既有语义一致）。要独立开关的话需要再加一个名字。
4. **`POST /v1/tasks` 的可用性依赖上游**：转发到 `POST /api/tasks`，上游要求裸 `application/json`、体 1–1.5 MB。我按 256 KB 设上限（比上游紧），如果客户端要在建任务时带大文档，这个上限需要和上游 1.5 MB 对齐。
5. **任务动作仍是 501**：`cancel`/`retry` 有入口但没有实现（上游确实没有端点）。客户端应该把它展示成"暂不可用"，而不是假装成功 —— 这也是任务书明确要求的"不要假装成功"。
6. **本地文档的并发边界**：flock 是跨进程的，但只在单机有效；`LocalDocument` 每次请求都重新 open 锁文件，写频率低（记忆/偏好/token），可接受。文件读坏一律 503，不会静默清空（`test_51` 钉住）。
7. **`track_upload_v1` 的历史遗留**：`test_watch_capabilities.py` 与 `docs/contracts/CLIENT_REPLY_20261111.md` 都没跟上，属另一条线的事，建议单独派一张小单收口（把 `CAPABILITY_KEYS` 改成从 `watch_capabilities.CAPABILITY_NAMES` 派生，别再手抄）。
8. 未做：未跑全仓 pytest（只跑了点名的 `test_watch_gateway.py` + 相邻的 `test_route_wiring.py` + `test_watch_capabilities.py` 取证）；未 commit。
