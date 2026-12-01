# 服务器改动任务书 S5（记忆并库：App 写的记忆必须进 JARVIS 的记忆库）

仓库 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（分支 feature/k3.1-control-plane；工作树另有未提交改动，**别 commit/reset/checkout**）。
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`；测试后台跑（`> /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/logs/x.log 2>&1 &`）。

## 背景（用户明确要求，别再打折扣）
现在 `POST/PATCH/DELETE /v1/memories` 写的是**网关本地 JSON 文件**，`GET /v1/memories` 只读引擎 `memory.db`。
结果：用户在 App 里建的记忆**进不了 JARVIS 的记忆**，对话时召回不到 —— 这是错的。用户原话：
"我不管从哪里发给 jarvis 的话最终都要到 jarvis。"
所以：**App 的记忆写入必须落在引擎的 facts 里**（`product_memory.MemoryStore`，`packaging/web_server.py:433` 注入的 `dev.memories`）。

## 引擎侧现状（已核）
- `GET /api/memories` → `dev.memories.list()`（`web_server.py:1990`）
- `POST /api/memories/<id>/correct` `{content}` → `dev.memories.correct()`；`POST /api/memories/<id>/delete` → `delete()`（`web_server.py:1072`、`1650-1708`，带 `launcher-session.lock` 的"对话忙则 409"保护）
- **没有"新建"端点**，fact 只由对话提炼产生。这就是缺口。

## 要做
### A. 引擎加"新建一条 fact"（`packaging/web_server.py`）
1. 新增 `POST /api/memories`（body `{"content": str, "source": str?}`，body ≤ 8 KiB，`Content-Type: application/json` 否则 415）：
   - 复用 `1650-1708` 那段**同样的** `launcher-session.lock` 保护（拿不到锁 → 409 `conversation_busy` + 中文 detail）；
   - `content` 非空、去空白后 1..4000 字符，否则 400 `memory_create_rejected`；
   - `row = self.dev.memories.add(content, "app-memory", source or "")`；
   - `add()` 对重复内容返回已存在的行、对 tombstone 里的内容返回 `{}`（既有语义）——**两种情况都要如实回**：
     新建成功 `201 {"memory": row, "created": true}`；重复 `200 {"memory": row, "created": false}`；墓碑命中 `200 {"created": false, "tombstoned": true}`（不伪造、不报 500）；
   - 新建成功后**触发一次记忆索引投影**（先找现有机制：`memory_index.MemoryIndex` / `memory_retention.maintain_mind` / 有没有现成的 sync 函数被别处调用；
     有就调它，没有就在报告里写明"索引由下一次定时任务拾取"，别自己发明线程）。
2. 测试写进 `packaging/test_product_memory.py` 或新建 `packaging/test_memory_create_api.py`：新建→`GET /api/memories` 能看到；重复内容 → `created:false` 且不新增行；删除后同内容再建 → `tombstoned:true`；body 超限 413；非 JSON 415；锁被占 → 409。
### B. 网关改成"代理引擎"，本地库退役（`packaging/watch_gateway.py`，S3/S4 加的本地实现就是它）
1. `POST /v1/memories`（客户端 body `{title, body, project_tag?, privacy_level?}`）→ 上游 `POST /api/memories`，`content = title + ("\n\n" + body if body 非空)`；
   把上游回包映射成客户端要的形状（见 C 的字段表）。
2. `PATCH /v1/memories/{id}` → 上游 `POST /api/memories/{id}/correct`（body `{"content": ...}`，由 title/body 拼）；
   `DELETE /v1/memories/{id}` → 上游 `POST /api/memories/{id}/delete`。
   引擎 404 → 客户端 404 `memory_not_found`；引擎 409 `conversation_busy` → 原样透传（中文 detail 保留）。
3. **`GET /v1/memories` 的输出形状统一**（引擎 fact → 客户端 `MemoryItem`）：
   `memory_id = fact.id`；`state = "confirmed"`（active）/`"excluded"`（deleted）等；`title` = content 第一行（≤80 字，超了截断加 …）；
   `body` = 其余部分；`project_tag = null`；`privacy_level = "normal"`；`created_at`/`updated_at`（ISO8601，UTC，带 Z 或 +00:00）。
   保留 S4 的合并逻辑只作为**兼容期**：若本地 `watch-memories.json` 里还有旧条目，一次性**迁移**成 fact（content = title+body，session="app-memory-migrated"），
   迁移成功后把该文件改名 `watch-memories.json.migrated-<时间戳>`；之后 GET 不再读它。
4. 能力开关不变（`memories_v1` 关掉仍 404 `capability_disabled`）。
5. 测试写进 `packaging/test_watch_gateway.py`：create/update/delete 都走假上游并断言路径与 body；上游 409/404 映射；迁移一次性且幂等（跑两次不重复建 fact）。

## 验证
- `packaging/test_watch_gateway.py`、`packaging/test_route_wiring.py`、`packaging/test_watch_capabilities.py`、`packaging/test_product_memory.py`（+ 新建的）全绿，贴末 10 行。
- 报告写 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/report_S5.md`：改动清单（文件:行号）、"App 写的记忆现在落在哪张表"的实证（跑一次新建然后 SELECT 出来贴上来）、索引/召回是否被拾取、遗留。
