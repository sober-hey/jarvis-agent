# S4 报告：收口 S3 的 4 个遗留点

日期：2026-11-25 · 分支 `feature/k3.1-control-plane` · **未 commit、未 reset、未 checkout、未碰 `data*/` `etc/` `bin/`、未改 `web_server.py`**
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`（3.12 / pytest 9.1）
改动前的三个文件已留档在 `.agent-20261125/before_S4/`（`watch_gateway.py` / `test_watch_gateway.py` / `test_watch_capabilities.py`）。

**一句话结论：4 条全部做完，5 条核对完成，三个点名的测试文件全绿且是原始输出贴在下文。有一处需要你拍板（记忆仍是两套存储，见 §6.1），另有一处文档位置与任务书写的不一致（见 §3.0），已按「客户端真正读的那份」处理并说明。**

---

## 1 · 记忆「能写但看不见」修掉了（S3 §4.1）

### 1.1 改了什么（`packaging/watch_gateway.py`，行号为改动后）

| 行 | 内容 |
|---|---|
| 9–26 | 模块 docstring：把「读只读引擎、写写本地」改成现在的真实语义（合并清单 + 引擎条目只读），并写清本地条目仍不进 `memory.db`、不进对话召回 |
| 58–62 | docstring 末尾指向 `docs/contracts/GATEWAY_ROUTES_20261125.md` 与 `CLIENT_REPLY_20261111.md §1` |
| 86 | `from datetime import datetime, timezone` |
| 268 | `MEMORY_MAX_STORED` 注释改成「超出按 `created_at` 最旧淘汰」 |
| 272 | 新常量 `MEMORY_ENGINE_ID_RE = re.compile(r"[0-9a-f]{32}")`：引擎条目 id 是 `uuid4().hex`，本地条目是 `mem-<16hex>`，靠它分开两个名字空间 |
| 284 | `GATEWAY_VERSION` `0.1.2` → **`0.1.3`**（对外可见语义变了：memories 回包新增 `storage`） |
| 860–865 | 新 `_memories_local_rows()`：读本地文档；**读坏一律 503**，绝不静默当成空清单 |
| 868–893 | 新 `_memory_sort_key()`：`created_at` 解析成时间戳（引擎的 `+00:00` 与本地 `Z` 都认，认不出的排最后、不 500），第二键为 `id` 保证同秒稳定 |
| 1766–1806 | `Gateway.trim_memories()` → **`Gateway.merge_memories(payload, local_rows, window)`**：引擎条目 `{**row, "storage":"engine"}` + 本地条目 `{**row, "storage":"gateway"}` → 按 `created_at` **倒序** → `q` 子串过滤（引擎用 `content`、本地用 `text`）→ `limit` 截断；上游其它字段原样保留（`next_cursor` 上游给就留、没给就没有） |
| 1409–1419 | `ROUTES` 注释更新；`PATCH|DELETE /v1/memories/{id}` 的正则放宽成 `mem-[0-9a-f]{16}|[0-9a-f]{32}`（不改这条，引擎条目根本匹配不到路由，只会得到「未知路径 404」，满足不了「明确回 409/501 + 中文说明」） |
| 2127–2133 | `_dispatch` 记忆分支：**200 之后无条件合并**（不再只在带查询串时裁剪）；本地文档读坏 → 503 |
| 2630–2745 | `_memories_write()`：① 引擎 id（32 hex）→ **`501 not_implemented`** + `"storage":"engine"` + 中文说明，不读 body、不碰本地文档、不碰上游；② 三处回包 `storage` 由 `"gateway_local"` 统一成 **`"gateway"`**（与 GET 清单里的行级标注一致）；③ 本地条目落盘前按 `created_at` 排序再 `[-200:]`，上限 200 时淘汰的是**最旧**的（原先按落盘先后） |
| 3462–3468 | `_memories_params()` docstring：`limit`/`q` 现在作用于**合并后的清单** |

行为口径（刻意保持与改动前一致的两条）：

1. **不带查询串 ⇒ 不裁剪**（客户端没要求，网关不替它删东西）；带了查询串才按 `limit`（1–200，默认 20）/`q` 裁剪 —— 与 S3 的 `_memories_params` 默认值语义完全一致，只把作用对象从「引擎清单」换成「合并清单」。
2. **上游非 200 原样透传**（5xx 不伪装成 200），所以引擎挂了时这条路由整体 5xx、不会只回本地条目 —— 宁可报错，也不让客户端以为「引擎记忆丢了」。这一条记在遗留 §6.3。

### 1.2 怎么验

新增 3 个用例（`packaging/test_watch_gateway.py`，编号接在 S3 的 `test_52` 之后）：

| 用例 | 钉住什么 |
|---|---|
| `test_53_memories_list_merges_gateway_and_engine_rows`（1496） | 写一条本地记忆 → `GET` 里**与引擎条目同列**（`[引擎新, 本地, 引擎旧]`，靠 `created_at` 倒序排列），本地那条 `storage:"gateway"`、字段形状 `{id,kind,text,created_at,updated_at,source,storage}`，引擎那条 `storage:"engine"` 且 `content` 等原字段不变；`limit=2` 跨两个存储截断；`q="乌龙茶"` 能搜到本地那条；**删本地条目 → 清单里消失、磁盘上也删掉** |
| `test_54_engine_memories_refuse_patch_and_delete`（1546） | 对引擎 id（`3`×32）`PATCH`/`DELETE` → **501** `{"error":"not_implemented","code":"not_implemented","storage":"engine","message":"…引擎…没有改动任何数据"}`（两个动作各验一遍）；之后**清单字节不变**、**本地文档字节不变**、**上游只收到 GET**（没假装成功、没静默改本地副本、没偷偷打上游） |
| `test_55_local_memory_cap_evicts_the_oldest`（1576） | 预置 200 条（`created_at` 递增）→ `POST` 一条 → 仍是 200 条，**被淘汰的是最旧的 `index=0`**，新的在末尾 |

同时改了 S3 的两个用例：

- `test_42`（1081，改名 `test_42_memories_read_merges_local_and_trims_locally`）：原来断言「不带查询串原样透传」，现在断言「不裁剪但每条带 `storage:"engine"`、清单已按 `created_at` 倒序、读不落文件」；limit/q/白名单/5xx 透传照旧；**新增**「本地文档读坏 → 503 `local_store_unavailable`、坏文件原地不动」。整个用例包进 `data_root()` 临时目录（否则会去读机器上的真 data root）。
- `test_43`（1131）：只把 `storage` 期望值从 `"gateway_local"` 改成 `"gateway"`。

原始输出见 §5（`packaging/test_watch_gateway.py`：**70 passed, 1 skipped, 2 subtests passed**，比 S3 的 67 passed 多出的 3 个就是 53/54/55）。

---

## 2 · `packaging/test_watch_capabilities.py` 转绿（S3 §3）

### 2.1 改了什么

**只改期望值，没放宽断言**：`list(caps) == CAPABILITY_KEYS` / `list(caps) == CAPABILITY_KEYS`（broken-file 用例里也是逐键断言 `enabled is False` + `state == "off"`）全部保留**精确集合 + 精确顺序**相等。

| 行 | 内容 |
|---|---|
| 32–41 | `CAPABILITY_KEYS` 从 6 个（`…, realtime_bus_v1, shortcuts_v1`）补齐成**当前真实集合 11 个**，顺序与 `watch_capabilities.CAPABILITY_NAMES` 逐字一致：`health_upload_v1, recording_upload_v1, approval_reason_v1, spend_v1, realtime_bus_v1, track_upload_v1, memories_v1, notifications_v1, tasks_write_v1, playback_receipts_v1, shortcuts_v1` |
| 36–39 | 新 `DEFAULT_ON_KEYS`（缺配置时按 on 读的 5 个：`shortcuts_v1` + S3 那 4 个），显式写出来，不再靠 `CAPABILITY_KEYS[:-1]` 这种位置推断 |
| 210–236 | `test_reply_matches_contract`：`realtime_bus_v1` / `track_upload_v1` 断言 `off` + 各自 `contract`；4 个新键断言 `{"enabled": True, "state": "on", "contract": …}`（文件里没写它们 ⇒ 按契约默认 on）；`shortcuts_v1` 仍是 `{"enabled": True, "state": "on"}` 且**不带** `contract` 字段 |
| 257–264 | `test_missing_file_keeps_uploads_off_but_shortcuts_on` → 改名 `test_missing_file_keeps_only_the_default_on_set_on`：逐键断言 `enabled == (name in DEFAULT_ON_KEYS)` 且 `state` 对得上。原来那句 `for name in CAPABILITY_KEYS[:-1]: assertFalse` 在「默认 on 集合从 1 个变 5 个」之后必然红，这是语义真的变了，不是断言松了 |

**为什么还是手抄一份名单、没有从 `watch_capabilities.CAPABILITY_NAMES` 派生**（S3 §4.7 的建议）：派生会让这条断言变成同义反复（模块漏一个名字，测试跟着漏，永远不会红）。这个文件的全部价值就是「回包里多一个/少一个键就炸」，所以名单留手抄，并在注释里点名它对应 `watch_capabilities` 的 11 个名字 —— 以后加开关不更新这里就会立刻红。

### 2.2 怎么验

`python -m pytest test_watch_capabilities.py -q` → **17 passed, 8 subtests passed**（改动前：`10 failed, 15 passed`，其中 8 个是 subtest）。原始输出见 §5。

---

## 3 · 文档同步

### 3.0 先说一个路径不一致（需要你知道，但已按实质处理）

任务书写的是 `docs/contracts/CLIENT_REPLY_20261111.md`，但**仓库 `work/mac-local/docs/contracts/` 里没有这个文件**（那边只有 3 份：`ALIPAY_AGENT_ARCHITECTURE.md` / `SHORTCUT_FORGE_CONTRACT_FOR_CLIENT.md` / `SRC_JARVIS_PLACEMENT.md`，且 `SHORTCUT_FORGE…` 是 **r10** 的旧版）。这份契约实际住在部署根的 **`/Volumes/扩展硬盘/软件开发/JARVIS/docs/contracts/CLIENT_REPLY_20261111.md`**（同目录有 `SHORTCUT_FORGE…` 的 **r11** 新版、`HEALTH_UPLOAD_CONTRACT.md` 等一整套客户端契约），`watch_gateway.py` / `watch_capabilities.py` 的 docstring 里引用的也正是这份。

所以我按「客户端真正读的那份」改：

- 改 `/Volumes/扩展硬盘/软件开发/JARVIS/docs/contracts/CLIENT_REPLY_20261111.md`
- 新增 `/Volumes/扩展硬盘/软件开发/JARVIS/docs/contracts/GATEWAY_ROUTES_20261125.md`

**没**往仓库里塞副本（两处已经不同代，复制只会加剧漂移）。这条记在遗留 §6.5：契约文档不在 git 里，改动无法 review/回溯，建议你定一处单一来源。

### 3.1 `CLIENT_REPLY_20261111.md` 改了什么

| 位置 | 内容 |
|---|---|
| §1.2 回包样例 | capabilities 从 5 个键补成**当前 11 个键**，新键给出默认状态（`realtime_bus_v1`/`track_upload_v1`/4 个新键均 `enabled:true, state:"on"`，各带 `contract`） |
| §1.2 样例下 | 一段说明：这份是 2026-11-25 的完整键表，11-11 定契约时只有前 5 个；`realtime_bus_v1`/`track_upload_v1` 是 11-23 加的、4 个新键是 11-25 加的；§1.3 第 1 条「不认识的键忽略」不变，老客户端不受影响 |
| **新增 §1.4「2026-11-25 增补：4 个新键」** | 4 个键 × `contract` × **默认状态（缺配置时 `on`）** × 对应入口的表；两条补充：`POST /v1/health/epoch-backfill` **没有独立开关**（骑 `health_upload_v1`，关掉健康上传它回 `404 capability_disabled`）、`track_upload_v1`/`realtime_bus_v1` 也在这份回包里但契约不在本文范围；末尾指向新文档 |

### 3.2 新增 `GATEWAY_ROUTES_20261125.md` 写了什么

8 组路由（= S3 新增的 11 条路由按入口分组），每组一张表：**方法 / 路径 / 体上限 / 限流每分钟 / 开关 / 上游或本地存储**，再逐条列**回包形状 + 错误码**：

1. `GET /v1/memories`（**S4 改写**：合并清单 + 每行 `storage`；含 `next_cursor` 语义说明）
2. `POST /v1/memories` + `PATCH|DELETE /v1/memories/{id}`（16K / 16K / 1K，本地 200 条上限，引擎条目 `501`）
3. `POST /v1/tasks`（256K，上游 201/400 `task_rejected`/404/413 透传）
4. `POST /v1/tasks/{t-12hex}/actions`（4K，`501 not_implemented`，只认 cancel/retry）
5. `GET|PUT /v1/notifications/preferences`（— / 8K，默认值 + 局部更新）
6. `POST /v1/notifications/register`（8K，去重、最多 10 条）
7. `POST /v1/voice/playback-receipts`（8K，上游 404 → 幂等 `200 {"ok":true,"recorded":false}`，5xx 不透写成成功）
8. `POST /v1/health/epoch-backfill`（4K，骑 `health_upload_v1`，S1 缺席 `501`，`HealthError` 码透传、中文 message 只进日志）

另附：通则一节（鉴权/限流/能力闸门/413/415/错误体/本地存储语义/时间格式）、一页速查表、**「客户端 1.0.85 已按此对接」**（写在文档抬头）、以及 §3「已知边界」（两套存储、任务动作仍 501、GET 依赖上游、256K vs 1.5MB、PATCH 现在是合法方法）。

---

## 4 · 生产配置里 4+1 个开关的实际值（只读检查，**没有改任何配置**）

**配置文件路径**：`/Volumes/扩展硬盘/软件开发/JARVIS/data-watch/capabilities.json`
（`etc/supervisor.toml` 的 `[service.watch-gateway]` 把它设成 `JARVIS_WATCH_STATE_DIR={base}/data-watch`，`JARVIS_WATCH_CAPABILITIES_FILE` 未设 ⇒ 网关默认取 `<state>/capabilities.json`；Linux 生产单元的对应路径是 `deploy/systemd/jarvis-watch-gateway.service` 里的 `/var/lib/jarvis-watch/capabilities.json`，同一套语义。）

| 开关 | 文件里写了什么 | 实际生效值 | 依据 |
|---|---|---|---|
| `memories_v1` | **没这个键** | **on**（`enabled: true`, `state: "on"`） | 属 `DEFAULT_ON_WHEN_UNCONFIGURED`，缺配置即 on |
| `notifications_v1` | **没这个键** | **on** | 同上 |
| `tasks_write_v1` | **没这个键** | **on** | 同上 |
| `playback_receipts_v1` | **没这个键** | **on** | 同上 |
| `health_upload_v1` | `{"state": "on"}` | **on** | 文件里显式 on |

做法：不靠肉眼看 JSON，直接用线上那份文件跑 `watch_capabilities.Capabilities(path).snapshot()`（只读），输出：

```
config file: /Volumes/扩展硬盘/软件开发/JARVIS/data-watch/capabilities.json (447 B, environment=production)
  memories_v1              state='on'  enabled=True  in_file=no(缺省)  default_on=yes
  notifications_v1         state='on'  enabled=True  in_file=no(缺省)  default_on=yes
  tasks_write_v1           state='on'  enabled=True  in_file=no(缺省)  default_on=yes
  playback_receipts_v1     state='on'  enabled=True  in_file=no(缺省)  default_on=yes
  health_upload_v1         state='on'  enabled=True  in_file=yes       default_on=no
  （旁证）track_upload_v1 / realtime_bus_v1 = on；shortcuts_v1 = 'retired' → 快捷指令路由 404
```

**结论：5 个全部是 on，没有需要改的文件，也没有要你批的改动。** 想关任何一个，就在上面那个文件的 `capabilities` 里写 `"<名字>": {"state": "off"}`（或 `"retired"`）—— 但请注意：**别在不相关的位置加半条非法条目**，一个非法条目会让整份文件作废、所有开关（含 `health_upload_v1`）一起变 off。

---

## 5 · 测试原始输出（末 10 行，后台跑，日志在 `.agent-20261125/logs/`）

**`packaging/test_watch_gateway.py`**（`logs/S4_watch_gateway.log`，全文只有下面 3 行）：

```
..................................s................................... [ 98%]
.                                                                        [100%]
70 passed, 1 skipped, 2 subtests passed in 95.46s (0:01:35)
```

**`packaging/test_watch_capabilities.py`**（`logs/S4_watch_capabilities.log`）：

```
.................                                                [100%]
17 passed, 8 subtests passed in 17.71s
```

**`packaging/test_route_wiring.py`**（`logs/S4_route_wiring.log`）：

```
...                                                                      [100%]
3 passed in 9.34s
```

（`-q` 模式下每个文件只有这两三行，`tail -10` 就是全文。三个都是**改动之后**跑的，跑完没有 commit。）

---

## 6 · 第 5 条核对：`POST /v1/tasks/{t-12hex}/actions` 的 cancel/retry 上游到底有没有能力

**结论：引擎有「取消」的内部实现，但没有 HTTP 端点；`retry` 连内部实现都没有。所以网关维持 501 是对的。**

查证（都在 `packaging/`，只读）：

| 事实 | 位置 |
|---|---|
| 上游只有 `POST /api/tasks`（建任务）和 `POST /api/tasks/chain-<64hex>/resume`（202，续跑链式任务） | `web_server.py:1067-1069`（`do_POST` 放行名单）、`1743-1748` |
| `GET /api/tasks`、`/api/tasks/background`、`/api/tasks/t-<12hex>`、`/api/tasks/chain-<64hex>` 全是**读** | `web_server.py:1767`、`1818-1819`、`1834-1837`、`1980` |
| **没有任何** `cancel` / `retry` / `abort` 路径（`web_server.py` 全文没有这两个词的路由） | — |
| 但引擎**内部**有真取消：`task_workers.cancel(ledger, tid)` 把 `queued/running/waiting_sir` 改成 `cancelled` 并记 `inflight_may_have_effects: True` | `task_workers.py:1556` |
| 它已被两处在用：spine 后端 `cancel()`、以及 Sir 在聊天里说「取消 t-…」 | `spine_task_backend.py:93`、`task_workers.py` 的 `handle` 分支 |
| 另有一套「审批门取消」：`task_api.cancel(data_dir, task_id)` 只落一个 `cancel_requested` 标记，拦下一步（k1 邮件批复在用）；`task_api.redo_paused_step(...)` 是**重做某个已暂停的审批步**，不是任务级 retry | `task_api.py:250`、`567`、`k1_approval_bridge.py:229` |

**要接的话（三件事，缺一不可）**：

1. **改引擎**：在 `web_server.py` 加一条 `POST /api/tasks/t-<12hex>/(cancel|retry)`（这属于引擎改动；S1–S4 按规矩都没碰 `web_server.py`），网关侧再把 `POST /v1/tasks/{id}/actions` 从 `_task_action` 的 501 改成代理。
2. **先定语义**：`cancel` 你要哪一种？`task_workers.cancel`（真改状态、停止后续派发与回报，但**在途调用可能仍会计费**）还是 `task_api.cancel`（只拦下一步、不动正在跑的那一步）。`retry` 没有现成实现 —— 最接近的是 `chain-<64hex>/resume`（只适用于链式任务）和 `redo_paused_step`（只适用于审批暂停步），任务级重试要新写。
3. **谁来批**：这是会**改变任务状态机**、并新增一个**引擎对外写入口**的改动，按既有规矩必须 **Sir 拍板**（我用 S3/S4 的权限不做）；拍完再由引擎线出实现、网关线接代理 + 补测试。

在那之前，客户端看到的仍是 `501 not_implemented` + 中文说明（不假装成功），`test_45` 钉住这一点。

---

## 7 · 遗留风险 / 需要你拍板的点

1. **记忆还是两套存储（本次只修了「看不见」）**：`storage:"gateway"` 的条目现在**看得见**了，但仍**不进**引擎 `memory.db`、**不进**对话召回、**不进**别的设备的引擎视角（它只在网关本地文档里，所有设备共享这一份）。要「写进去就能被召回」，只能让引擎开一个新建记忆的写入口（`MemoryStore.add()` 现成，`POST /api/memories` 还没有）。这是产品决定，不是顺手能改的 —— 需要你拍板派单。
2. **引擎条目改/删回的是 501（不是 409）**：任务书给的是「409/501」。我选 501 `not_implemented` 而不是 409，因为引擎**有这个能力**（`POST /api/memories/<id>/(correct|delete)`）、只是网关没接且在 deny 名单里 —— 说「没实现」比说「状态冲突」更准确，也更容易在客户端展示成「暂不可用」。如果你更想要 409，我改成 `409` + 新错误码（要往 `NEW_CODED_ERRORS` 加一个词）即可，只动一行。
3. **`GET /v1/memories` 依赖上游**：引擎 5xx 时整条 5xx（不会只回本地条目）。这是故意的（怕客户端以为引擎记忆丢了），但代价是「引擎挂了 → 客户端连自己刚写的本地记忆也看不到」。要改成「引擎挂了也回本地条目 + 一个 `degraded:true` 标记」，得定一个新的回包形状，需要你点头。
4. **`POST /v1/tasks` 体上限 256 KiB 比上游 1.5 MB 紧**（S3 遗留，这次没动）：客户端带大文档建任务会被网关 413。要对齐就改 `LIMIT_TASK_CREATE`，但那会把网关变成 1.5 MB 的转发面，需要单独评估。
5. **契约文档不在 git 里**：`CLIENT_REPLY_20261111.md` 与新增的 `GATEWAY_ROUTES_20261125.md` 都只在部署根 `JARVIS/docs/contracts/`（非 git 仓库），仓库里 `docs/contracts/` 是另一份更新更慢的子集（`SHORTCUT_FORGE` 那边还是 r10）。**这两份文档的改动这次没有任何版本历史**，建议你把契约目录纳进仓库或单独建一个 docs 仓库。
6. **`storage` 值从 `gateway_local` 改成 `gateway`**：S3 那一版没发布过，所以不算破坏兼容；但如果客户端 1.0.85 已经从 S3 的回包里抄了 `gateway_local` 这个字符串，需要按 `gateway` 改（新文档里写的是 `gateway`）。
7. **本地文档的并发/单机边界**（S3 §4.6 原样保留）：flock 跨进程但只在单机有效；`LocalDocument` 每个请求重开锁文件。写频率低（记忆/偏好/token），可接受。
8. **没做的**：未跑全仓 pytest（只跑了点名的三个文件 + 本地手工验了 `merge_memories` 的排序/截断/坏输入）；未 commit；未改 `web_server.py`、未改任何生产配置、未碰工作树里另一条线的改动。

---

## 8 · 改动清单

| 文件 | 改动 |
|---|---|
| `packaging/watch_gateway.py` | 记忆读改成引擎+本地合并清单；`storage` 行级标注；引擎条目改/删 501；本地上限按最旧淘汰；`GATEWAY_VERSION` 0.1.3；docstring/注释同步 |
| `packaging/test_watch_gateway.py` | `test_42` 改写、`test_43` 期望值、新增 `test_53/54/55` |
| `packaging/test_watch_capabilities.py` | 期望集合补齐到 11 个（精确相等未放宽）、`DEFAULT_ON_KEYS`、contract/缺配置两个用例更新 |
| `docs/contracts/CLIENT_REPLY_20261111.md`（部署根） | §1.2 补齐 11 键 + 新增 §1.4「4 个新键与默认状态」 |
| `docs/contracts/GATEWAY_ROUTES_20261125.md`（部署根，**新增**） | 8 组路由表（方法/路径/体上限/开关/上游或本地/错误码）+ 通则 + 已知边界 + 「客户端 1.0.85 已按此对接」 |
| `.agent-20261125/before_S4/`（新增） | 三个被改文件的改动前副本 |
| `.agent-20261125/logs/S4_*.log`（新增） | 三个测试文件的原始输出 |

**没碰**：`web_server.py`、任何 `data*/`（含 `data-watch/capabilities.json`，只读）、`etc/`、`bin/`、工作树里另一条线的未提交改动；未 commit / reset / checkout。
