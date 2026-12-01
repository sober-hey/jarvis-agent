# 服务器改动任务书 S6（记忆：只读 + 纠错 + 删除；**取消新建**）

仓库 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（分支 `feature/k3.1-control-plane`；工作树另有未提交改动，**别 commit/reset/checkout**）。
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`；测试后台跑（`> /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/logs/x.log 2>&1 &`）。

## 用户口径（这是产品语义，不许再打折）
> "App 通过账号登录直连背后的 JARVIS，我发的所有东西都要经过 JARVIS，那记忆也是 JARVIS 进行总结，你 app 总结个什么又新建个什么？"

即：**记忆只能由 JARVIS 从对话里总结产生。App 不"新建"记忆。**
App 记忆页只做三件事：**看（读 JARVIS 的 facts）、纠错（改内容）、删除**。
（上一条任务书 S5 已作废并已终止，不要按它做；`web_server.py` 本轮**一个字都不许改**。）

## 现状（S3/S4 留下的，要改掉）
`packaging/watch_gateway.py` 里 S3/S4 加了一套"网关本地记忆库"：
`LocalDocument`/`_memories_document()`/`_memories_local_rows()`/`merge_memories()`/`_memories_write()`、`MEMORY_MAX_STORED`、
`mem-<16hex>` 命名空间、以及 `POST/PATCH/DELETE /v1/memories` 写本地 JSON 的路由。
**其中 `LocalDocument` 这套通用文档设施要给通知偏好继续用（别删）**，只退役"记忆"这一用法。

## 要做
1. **`GET /v1/memories`**：只读上游 `GET /api/memories`（引擎 `MemoryStore.list()`，facts 表），不再合并本地文件。
   映射成客户端 `MemoryItem` 形状（客户端字段见下），支持 `limit`（默认 20，上限 200）与 `q`（按 title+body 子串过滤）：
   ```
   memory_id = fact["id"]
   state     = "confirmed"（status=active）/ "excluded"（status=deleted）/ 其它原样
   title     = content 第一行（≤80 字，超出截断并加 "…"）
   body      = content 剩余部分（没有则空串）
   project_tag = null
   privacy_level = "normal"
   created_at / updated_at = ISO8601（UTC，带 +00:00 或 Z；updated_at 无则 null）
   ```
   上游 5xx → 502 `upstream_unavailable`；上游不可达 → 503（沿用文件里既有映射）。
2. **`PATCH /v1/memories/{id}`**（body `{title?, body?, state?}`）→ 上游 `POST /api/memories/{id}/correct`，body `{"content": title + ("\n\n"+body if body else "")}`；
   客户端只给了 body 没给 title 时，content = body。`state` 字段不支持 → 400 `memory_field_unsupported`（别静默忽略）。
3. **`DELETE /v1/memories/{id}`** → 上游 `POST /api/memories/{id}/delete`（无 body）。
   上游 404 → 客户端 404 `memory_not_found`；上游 409 `conversation_busy` → 原样透传（保留中文 detail）。
4. **`POST /v1/memories` 取消**：回 `405`，body：
   `{"error": "memory_create_not_allowed", "detail": "记忆由 JARVIS 从对话中总结生成，App 不新建。想记什么直接跟 JARVIS 说。"}`
   （路由保留但一律 405，比直接 404 更能说明原因；写进契约文档。）
5. **迁移/清理**：本地 `watch-memories.json` 里若已有条目（S3/S4 期间可能被写进过），**不要迁移进 facts**（用户明确不要 App 造记忆）；
   改为把文件改名 `watch-memories.json.retired-<时间戳>` 并在报告里列出里面有几条、内容摘要（让用户自己判断要不要手工处理）。
6. **文档**：更新 `docs/contracts/GATEWAY_ROUTES_20261125.md` 的记忆一节：读/纠错/删除三条 + 新建 405 的理由；`CLIENT_REPLY_20261111.md` 不必改（capabilities 键不变）。

## 验证
- `packaging/test_watch_gateway.py`、`packaging/test_route_wiring.py`、`packaging/test_watch_capabilities.py` 全绿（把 S3/S4 写本地库的用例**替换**成新语义用例，不是删断言了事）：
  GET 映射字段正确（含 title/body 拆分与 state）；PATCH/DELETE 打到上游正确路径与 body；上游 409/404 映射；POST → 405 带那句话；能力关 → 404 capability_disabled。
- 报告写 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/report_S6.md`：改动清单（行号）、被退役的本地库代码清单、`watch-memories.json` 里原有条数、测试末 10 行。
