# 服务器改动任务书 S7（记忆路由整体退役：App 不做记忆，这是后端的事）

仓库 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（分支 feature/k3.1-control-plane；别 commit/reset/checkout）。只允许改：
`packaging/watch_gateway.py`、`packaging/test_watch_gateway.py`、`packaging/capabilities.py`（若需）、`packaging/test_watch_capabilities.py`、
`/Volumes/扩展硬盘/软件开发/JARVIS/docs/contracts/GATEWAY_ROUTES_20261125.md`、`/Volumes/扩展硬盘/软件开发/JARVIS/docs/contracts/CLIENT_REPLY_20261111.md`。
**不许改 `web_server.py`。**

## 用户口径（最终版，覆盖此前所有关于记忆的决定）
> "纠错/删除不要保留；并且 App 记忆页也不要，这些都是 jarvis 后端的事儿。"

即：**客户端完全不碰记忆。** 所以网关**不需要**任何 `/v1/memories` 路由（读也不需要）。

## 要做
1. 删除 S3/S4 加的全部记忆相关路由：`GET/POST/PATCH/DELETE /v1/memories`（连同 `_memories_write`、`_memories_local_rows`、`merge_memories`、
   `MEMORY_*` 常量、`mem-<16hex>` 命名空间、`memories` 的 RATE_LIMITS/TIMEOUTS/CAPABILITY 映射、`NEW_CODED_ERRORS` 里只给记忆用的码）。
   **保留** `LocalDocument` 等通用文档设施（通知偏好仍在用）。
2. `packaging/capabilities.py`：移除 `memories_v1` 键；同步 `packaging/test_watch_capabilities.py` 的精确集合断言。
3. 网关版本 `GATEWAY_VERSION` 提到 `0.1.4`（对外可见行为又变了：少了 4 条路由与 1 个键）。
4. 文档：
   - `GATEWAY_ROUTES_20261125.md`：把记忆一节改成"**无路由**：记忆是 JARVIS 后端从对话中总结的产物，客户端不读不写；`/v1/memories` 一律 404"，
     并写明作废原因（2026-11-25 晚 用户拍板）。
   - `CLIENT_REPLY_20261111.md`：§1 的 capabilities 键表去掉 `memories_v1`，加一行说明"2026-11-25 移除（客户端不再有记忆页）"。
5. 测试：`packaging/test_watch_gateway.py` 里 S3/S4 的记忆用例**删掉**（不是改断言成 404——这些路由就不该存在），
   另加一条负控：`GET/POST/PATCH/DELETE /v1/memories`（含任意 id）→ **404 unknown_path**，且**不碰上游**（用假上游断言 `requests == []`）。
6. 本地遗留：若生产 data root 里有 `watch-memories.json`，把它改名 `watch-memories.json.retired-<时间戳>`（在报告里列出原有条数与内容摘要，**不导入任何库**）。

## 验证
`test_watch_gateway.py`、`test_route_wiring.py`、`test_watch_capabilities.py` 全绿，贴末 10 行。报告写 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/report_S7.md`。
