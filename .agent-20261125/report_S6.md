# 服务器改动报告 S6（记忆：只读 + 纠错 + 删除；取消新建；退役本地库）

> 仓库：`/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（分支 `feature/k3.1-control-plane`，**未 commit / 未 reset / 未 checkout**）
> 范围：`packaging/watch_gateway.py`、`packaging/test_watch_gateway.py`、`docs/contracts/GATEWAY_ROUTES_20261125.md`（部署根，非 git 仓库）
> **`packaging/web_server.py` 本轮一个字节都没改**（`git diff` 里它的改动全部是既有的、与记忆无关的 `global-view` / `mode_flags` / 背景任务 WHERE；文件里 `memory_create|app-memory` 命中数 = 0）
> 时间：2026-11-25 18:26（UTC+08:00）

---

## 0 · 一句话结论

App 的记忆页现在只剩三件事：**看**（`GET /v1/memories` 读引擎 `facts` 表并映射成客户端 `MemoryItem`）、**纠错**（`PATCH` → 上游 `POST /api/memories/<id>/correct`）、**删除**（`DELETE` → 上游 `POST /api/memories/<id>/delete`）。
**新建取消**：`POST /v1/memories` 一律 `405 memory_create_not_allowed`，body 就是任务书那句中文。
S3/S4 那套「网关本地记忆库」（`watch-memories.json` + `mem-<16hex>` 名字空间 + 合并逻辑）**整条退役**，通用文档设施 `LocalDocument` 保留（通知偏好/推送 token 还在用）。
三个测试文件 91 个用例全绿（`OK (skipped=1)`）。

---

## 1 · 改动清单（文件:行号）

### 1.1 `packaging/watch_gateway.py`

| 行号 | 改动 |
| --- | --- |
| 9–32 | 模块 docstring：删掉 S3/S4「三份本地文档 + 合并」的叙述，改写为 S6 语义（记忆只有引擎一个来源；读/纠错/删除三条；新建 405 的理由；旧文件只退役不迁移） |
| 97 | 删掉 `from datetime import datetime, timezone`（唯一用户 `_memory_sort_key` 已退役） |
| 259 | `LIMIT_MEMORY` 注释改成「一条记忆的纠错体：title + body」 |
| 272–282 | 常量换血：删 `MEMORY_TEXT_CHARS` / `MEMORY_MAX_STORED` / `MEMORY_KIND_RE` / `MEMORY_ENGINE_ID_RE`；新增 `MEMORY_TITLE_CHARS = 80`、`MEMORY_CONTENT_CHARS = 1000`（引擎 `product_memory.bounded()` 的 1–1000 字） |
| 295 | `GATEWAY_VERSION` `0.1.3` → **`0.1.4`** |
| 382 / 406 | 限流桶 `memories_write: 30` 保留；`TIMEOUTS` 新增 `"memories_write": 30`（纠错/删除要抢 `launcher-session.lock`，对话忙时引擎要等到 409） |
| 504–511 | `NEW_CODED_ERRORS` 新增 `upstream_unavailable`、`memory_field_unsupported` |
| 874–893 | **新增** `_retired_memories_path()` + `retire_memories_store()`：只做改名退役，**不迁移进 facts**，返回原有条数 + 前 20 条摘要 |
| 1455–1470 | 路由表改写：`GET /v1/memories`（上游代理，注释改成 S6）／`PATCH`+`DELETE /v1/memories/(?P<memory>[0-9a-f]{32})`（本地处理，转上游 correct/delete）／`POST /v1/memories`（保留但 405） |
| 1497–1504 | `FORBIDDEN_EXCEPTIONS` 注释：deny 名单**一个字没放宽**，correct/delete 是本地处理函数直接调 `forward()`，不经代理匹配 |
| 1806–1888 | `merge_memories()` **换成** `map_memories()` + `memory_item()` + `_memory_state()` + `_memory_title_body()` + `_memory_iso()`（facts → MemoryItem；limit/q 在映射后本地生效） |
| 2143–2150 | `_dispatch`：`memories` 桶的窗口从「有查询串才算」改成**恒有窗口**（默认 `limit=20`） |
| 2214–2221 | `_dispatch` 代理回程：上游 5xx → `502 upstream_unavailable`；200 → `Gateway.map_memories(payload, memories_window)` |
| 2270 | `_local`：`_memories_write(groups, method)`（不再传 `device_id`，本地库没了用不上） |
| 2721–2841 | **`_memories_write` 整段重写** + 新增 `_memories_create_refused()`、`_memory_edit()`；删掉 `_memory_fields()`、`_find_memory()` |
| 3539–3547 | `_memories_params` docstring 更新（窗口恒生效、作用于映射后的 MemoryItem） |
| 3915–3925 | CLI 新增 `retire-memories-store`（**放在 `_gateway_from_env()` 之前**：这个维护命令只需要 data root，不该因为 `/var/lib/jarvis-watch` 权限而失败） |
| 4058–4061 | usage 串补 `retire-memories-store` |

新语义的关键实现（行号）：`_memories_create_refused` 2726–2735（405 + 那句中文，不读 body、不碰上游）、`_memories_write` 2737–2803（PATCH→correct、DELETE→delete、404/409/5xx/其它 4xx 映射）、`_memory_edit` 2805–2842（title/body 拼 `content`；`state` → 400 `memory_field_unsupported`；>1000 字 → 400）。

### 1.2 `packaging/test_watch_gateway.py`（S3/S4 的本地库用例**替换**成新语义，不是删断言）

| 行号 | 用例 |
| --- | --- |
| 1081–1133 | `test_42_memories_read_maps_engine_facts_to_memory_items`：字段表恰好 8 个（无 `storage`）、title/body 拆分、`active→confirmed`/`deleted→excluded`、`updated_at` 为 null、title 超 80 字截断加 `…`、读不建本地文件 |
| 1135–1188 | `test_43_memories_read_window_and_upstream_errors`：默认窗口 20、`limit` 生效、`q` 匹配 title+body、查询串不下传、白名单 6 种 400、上游 5xx → `502 upstream_unavailable`、上游回包不是清单 → `502 upstream_failed` |
| 1406–1446 | `test_50`：四个记忆路由的能力开关注释 + id 形状换成 32 hex（关掉 → 404 `capability_disabled` 仍然先于 405） |
| 1484–1510 | `test_52`：`POST /v1/memories` 从 413 表里移出（405 先于读 body），单列断言「挨 405、不碰上游」 |
| 1512–1562 | `test_53_patch_forwards_to_engine_correct`：路径/方法 = `POST /api/memories/<id>/correct`、体 = `{"content": title + "\n\n" + body}`、Content-Type 归一化成裸 `application/json`、只给 body 时 content=body、`state` → 400 `memory_field_unsupported`、未知字段/空体/超长 → 400 且都不碰上游、回包是 MemoryItem |
| 1564–1607 | `test_54_patch_and_delete_map_engine_errors`：上游 404 → `memory_not_found`（中文 message）、409 `conversation_busy` → **原样透传含中文 detail**、5xx → `502 upstream_unavailable`、其它 4xx 原样透传 |
| 1609–1676 | `test_55_delete_forwards_and_create_is_405`：DELETE 打到 `/delete`、体 `{}`；POST → 405 + 精确 body 且不碰上游、不写本地；**旧 `watch-memories.json` 放那儿也不被读、不被合并、内容一字节不动**；`retire_memories_store()` 改名（`.retired-<stamp>`）、报 count=1、零上游请求、二次调用幂等 |

### 1.3 `docs/contracts/GATEWAY_ROUTES_20261125.md`（部署根，不在 git 里）

| 行号 | 改动 |
| --- | --- |
| 1 / 6 / 10 | 标题与「适用网关」版本 `0.1.3` → `0.1.4`；注明「记忆这一组在 S6 改写过」 |
| 24 | 通则「本地存储」一行加了「S6 起记忆不在这一列，只剩通知偏好与推送 token」 |
| 31–70 | §1.1 重写：唯一来源 = 引擎 facts，给出 `MemoryItem` 回包样例与 8 个字段的逐项规定、默认窗口 20、`502 upstream_unavailable`、「S6 相对 S4 的 4 条可见变化」 |
| 72–113 | §1.2 重写：纠错/删除打到引擎、`{id}` 只认 32 hex、title/body 拼法、1000 字上限、`state` → 400 `memory_field_unsupported`、**纠错会换 `memory_id`（客户端必须用回包 id 覆盖）**、DELETE 上游体 `{}`、**POST 405 的 body 与「为什么是 405 不是 404」**、上游 404/409/其它 4xx/5xx 的映射表 |
| 185–186 | 一页速查两行改写（记忆读=引擎→MemoryItem；记忆纠错/删除/新建=405） |
| 198–207 | 已知边界：① 记忆唯一主人是 JARVIS（旧库已退役、不迁移）③ 上游 5xx → 502 ⑤ deny 名单没放宽、correct/delete 由网关自己拼 ⑥ PATCH 不改状态 ⑦ 纠错换 id |

`CLIENT_REPLY_20261111.md` **未改**（capabilities 键不变，`memories_v1` 的 `contract: memories/1` 不变，能力语义也没变）。

---

## 2 · 被退役的本地库代码清单（全部从 `watch_gateway.py` 删除）

行号是 **S6 动手前**（= S4 收口后）的位置。

| 旧行号 | 符号 | 处置 |
| --- | --- | --- |
| 267 | `MEMORY_TEXT_CHARS = 2000` | 删（换成 `MEMORY_CONTENT_CHARS = 1000`，跟引擎 `bounded()` 对齐） |
| 269 | `MEMORY_MAX_STORED = 200` | 删（本地库的 200 条上限，随库退役） |
| 271 | `MEMORY_KIND_RE` | 删（`kind` 字段是本地库的，客户端 MemoryItem 没有它） |
| 273 | `MEMORY_ENGINE_ID_RE` | 删（不再需要区分 `mem-<16hex>` / 32hex 两个名字空间） |
| 855–857 | `_memories_document()` | 删（`watch-memories.json` 的 `LocalDocument`） |
| 860–865 | `_memories_local_rows()` | 删（GET 合并用的本地行） |
| 868–899 | `_memory_sort_key()` | 删（只用于「引擎 + 本地」合并排序；现在保持引擎给的 `created_at` 倒序） |
| 1765–1810 | `merge_memories()` | 删（换成 `map_memories()`） |
| 2128–2132 | `_dispatch` 里的合并调用（`Gateway.merge_memories(payload, _memories_local_rows(), …)`） | 删（换成 `map_memories` + 5xx 映射） |
| 2633–2725 | `_memories_write()`（POST 建本地条目 / PATCH 改本地条目 / DELETE 删本地条目 / 引擎 id → 501） | 整段重写 |
| 2727–2760 | `_memory_fields()`（`kind`/`text`/`source` 校验） | 删 |
| 2762–2767 | `_find_memory()`（本地 `memory_not_found`） | 删 |
| 1427–1433 | 旧四条路由（`mem-[0-9a-f]{16}` 名字空间 + 本地写） | 换成新的四条（GET 代理 / PATCH / DELETE / POST 405） |
| 212 | 模块 docstring 里「三份本地 JSON 文档」的例外声明 | 改写（只剩两份） |

**保留**（任务书点名别删）：`LocalDocument`（`read`/`update`/`_write_unlocked`/flock/`_store_broken`）、`_notification_prefs_document()`、`_push_tokens_document()`、`_now_iso()`、`local_store_unavailable` 错误码 —— 通知偏好与推送 token 仍走这套。

本地库写入通道彻底消失的旁证：`grep -n "watch-memories" packaging/watch_gateway.py` 只剩 3 处非读写引用（docstring、退役注释、`_retired_memories_path()`），没有任何 `LocalDocument` 指向它。

---

## 3 · `watch-memories.json` 里原有条数

**0 条（文件根本不存在）** —— 不需要改名，`retire-memories-store` 是空跑。

两个 data root 都查过（本机 JARVIS 用 `JARVIS_BASE` 重定向路径，两种解析都试了）：

```
$ env -u JARVIS_DATA_ROOT … watch_gateway.py retire-memories-store
{"count": 0, "exists": false, "items": [], "path": "/var/lib/jarvis/loop-data/watch-memories.json", "renamed_to": null}

$ JARVIS_BASE=/Volumes/扩展硬盘/软件开发/JARVIS … watch_gateway.py retire-memories-store
{"count": 0, "exists": false, "items": [], "path": "/Volumes/扩展硬盘/软件开发/JARVIS/data/loop-data/watch-memories.json", "renamed_to": null}

$ ls /Volumes/扩展硬盘/软件开发/JARVIS/data/loop-data/watch-*   →   (无)
$ find data data-watch data-dev BASE -maxdepth 3 -name "watch-memories*"   →   (空)
```

说明：S3/S4 的写入口只在「客户端真的调过 `POST /v1/memories`」时才会建这个文件；本机从来没有客户端写过，所以没有残留。**Linux 生产机（`/var/lib/jarvis/loop-data`）请在重启网关前跑一次**：

```bash
/opt/jarvis/venv/bin/python /opt/jarvis/code/packaging/watch_gateway.py retire-memories-store
```

它会把文件改名成 `watch-memories.json.retired-<UTC时间戳>`、打印条数与前 20 条摘要（id/kind/created_at/text 前 120 字），**不迁移进 facts、不删、不碰上游**；没有文件就原样回 `count: 0`。若生产上真有几条，把打印出来的清单发给 Sir，由他自己决定（我的建议：**不要**手工塞回引擎 —— 那还是在让 App 造记忆）。

---

## 4 · 验证

### 4.1 三个测试文件（后台跑，日志 `.agent-20261125/logs/s6_final.log`）

命令：`cd packaging && <venv>/python -m unittest test_watch_gateway test_route_wiring test_watch_capabilities`
（另有两份分跑日志：`logs/s6_watch_gateway.log` 71 tests OK、`logs/s6_wiring_caps.log` 20 tests OK）

末 10 行：

```
2026-11-25T18:25:33 device=- route=shortcut_health status=404 ms=0
2026-11-25T18:25:33 device=- route=shortcut_file status=404 ms=0
.2026-11-25T18:25:34 device=watch-1 route=capabilities status=200 ms=0
.2026-11-25T18:25:35 device=watch-1 route=capabilities status=200 ms=0
.
----------------------------------------------------------------------
Ran 91 tests in 102.234s

OK (skipped=1)
exit=0
```

任务书点名的六类断言都在（`test_42`/`43`/`53`/`54`/`55` + `test_50`/`52`）：GET 映射字段（含 title/body 拆分与 state）、PATCH/DELETE 打到上游正确路径与 body、上游 409/404 映射、POST → 405 带那句话、能力关 → 404 `capability_disabled`。

### 4.2 真引擎 schema 的对齐检查（不是假上游，跑完就删临时库）

用真的 `product_memory.MemoryStore`（临时目录里的 memory.db）走一遍 add → list → 网关映射 → correct → 映射 → delete：

```
facts rows: [{"id":"2e53a71c…","content":"Sir 不吃香菜","normalized":"sir不吃香菜", … "created_at":"2026-11-25T10:26:36.718527+00:00","version":1,"status":"active","supersedes":null}, …]
mapped: {"memories":[{"memory_id":"2e53a71c…","state":"confirmed","title":"Sir 不吃香菜","body":"",
          "project_tag":null,"privacy_level":"normal","created_at":"2026-11-25T10:26:36.718527+00:00","updated_at":null},
         {"memory_id":"a54bffbd…","state":"confirmed","title":"Sir 喜欢喝乌龙茶","body":"不加糖，热的就行", … }]}
after correct, count = 2 | deleted-corrected id present: False
after mapped ids: ['7560f437…', 'a54bffbd…']
after delete, active ids: ['a54bffbd…']
q filter: ['Sir 不吃香菜']
```

两条实证：

1. **facts 的字段就够映射**：`content` 第一行 → `title`，其余 → `body`，`status` → `state`，`facts` 表没有 `updated_at` → `null`（照任务书「无则 null」）。
2. **纠错会换 id**（这条已写进契约文档 §1.2 和已知边界 ⑦）：引擎 `correct()` 是「旧行标 `corrected` + 插一条新 fact（`version+1`、`supersedes` 指旧 id）」，所以 `PATCH` 回包里的 `memory_id` 是**新 id**，客户端必须拿它覆盖本地那条，否则再改/删就是 `404`。

---

## 5 · 与任务书的两处偏差（都写清了理由，等 Sir 裁决）

1. **「上游不可达 → 503」这条做不到同时「沿用文件里既有映射」**：`forward()` 的既有映射是**不可达 → `502 upstream_failed`**、**超时 → `504 upstream_timeout`**（`watch_gateway.py:1675–1681`），文件里根本不存在「不可达 → 503」的映射。我按「沿用既有映射」执行：**上游不可达 = 502 `upstream_failed`**，没另造一个 503。（5xx → `502 upstream_unavailable` 这条照任务书做了。）
2. **DELETE 打到上游的 `delete` 端点时体是 `{}` 而不是真空体**：`web_server.memory_post()`（`web_server.py:1653–1670`）要求 `Content-Type: application/json` 且 `1 ≤ Content-Length ≤ 8192`，然后 `json.loads` 后比对 `set(payload) == set()` —— 真发**空体**会被它当 `invalid_length` 拒成 400。所以网关自己拼一个 `{}` 发过去（客户端那一侧仍然可以「无 body 或 `{}`」，契约上没变）。这条不改 `web_server.py`，只是适配它现有的严格校验。

---

## 6 · 遗留 / 需要 Sir 或客户端配合的事

1. **客户端必须跟着改（1.0.85 的对接代码会坏）**：
   - `GET /v1/memories` 的条目从「引擎原始行 + `storage`」变成 `MemoryItem`（`memory_id/state/title/body/project_tag/privacy_level/created_at/updated_at`），**`storage` 字段消失**、`id/content/status` 不再返回；
   - `POST /v1/memories` 现在恒 `405`（客户端应把「新建记忆」入口整个去掉，而不是留在那儿报错）；
   - `PATCH` 后会换 `memory_id`（见 §4.2）；
   - 不带查询串时清单固定 20 条（原来是全量）。
2. **部署要重启网关**才生效（`GATEWAY_VERSION` 从 `0.1.3` → `0.1.4`，客户端可用它判断服务端是否已升级）；Linux 生产机重启前先跑 §3 那条 `retire-memories-store`。
3. **`PATCH` 只改内容不改状态**是刻意的：想「让这条记忆消失」只有删除一条路（引擎那边是逻辑删除 + tombstone，历史行不物理擦除 —— 如果 Sir 要的是「彻底抹掉」，那是引擎侧的另一张单）。
4. **契约文档仍不在 git 里**：`GATEWAY_ROUTES_20261125.md` 与 `CLIENT_REPLY_20261111.md` 只在部署根 `JARVIS/docs/contracts/`，这次改动同样没有版本历史（S4 报告 §5.5 提过，仍未解决）。
5. **`Handler` 现在真的会往上游发 `POST /api/memories/<id>/(correct|delete)`**，而这两条路径仍在网关的 deny 前缀名单里 —— 这是有意的：deny 名单管的是**代理转发**，本地处理函数拼路径不受它约束；但下一个改这块的人需要知道「deny 名单不代表这两条端点没被调用」，已在代码注释（1497–1504）和契约边界 ⑤ 里写明。
6. 工作树里 `packaging/` 下 200+ 文件的未提交改动仍然在（不是本轮产生），本轮没有 commit —— 按任务书要求。