# 服务器改动任务书 S4（把 S3 自己列出的 4 个遗留点收口）

仓库 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（分支 feature/k3.1-control-plane；工作树里有另一条线的未提交改动，**别碰、别 commit/reset/checkout**）。
只读你的前一轮报告与代码：`/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/report_S3.md`（S3 的 §4 遗留风险 4 条就是本任务清单）。

## 要做
1. **记忆"能写但看不见"必须修掉**（S3 §4.1）：`GET /v1/memories` 现在只读引擎 `memory.db`，而 POST/PATCH/DELETE 写的是网关本地 `watch-memories.json`。
   改成：`GET /v1/memories` 返回 **引擎条目 + 网关本地条目** 合并（每条带 `"storage": "engine"|"gateway"`），按 `created_at` 倒序，
   `limit`/`q` 对合并后的列表生效；本地条目上限仍 200（超出按最旧淘汰）。
   对引擎条目做 PATCH/DELETE → 明确回 `409`/`501` + 中文说明（不许假装成功、不许静默改本地副本）；
   本地条目照常可改可删。回包里 `"next_cursor"` 语义保持与改动前一致（没有就沿用空值）。
   测试：写一条本地记忆 → `GET` 能看到它（`storage: "gateway"`）且与引擎条目同列；删本地条目 → 消失；删引擎条目 → 501/409 且清单不变。
2. **`packaging/test_watch_capabilities.py` 转绿**（S3 §3 的 10 failed 是它把开关名单写死、漏了 11-23 加的 `track_upload_v1`，本任务顺手补齐）：
   把期望集合更新为**当前真实集合**（含 `track_upload_v1` 与 S3 新加的 4 个：`memories_v1`/`notifications_v1`/`tasks_write_v1`/`playback_receipts_v1`），
   **不要**把断言放宽成"包含即可"——仍用精确集合相等。跑完把该文件贴成全绿。
3. **文档同步**：`docs/contracts/CLIENT_REPLY_20261111.md`（§1 capabilities 清单）补 4 个新键与该键的默认状态；
   另在 `docs/contracts/` 下新增 `GATEWAY_ROUTES_20261125.md`：把 S3 新增的 8 组路由（方法/路径/体上限/开关/上游或本地存储/错误码）列成表，
   并写明"客户端 1.0.85 已按此对接"。
4. **确认 4 个新开关在生产配置里的实际值**（只读检查，把**文件路径 + 当前值**写进报告）：
   `memories_v1` / `notifications_v1` / `tasks_write_v1` / `playback_receipts_v1` / `health_upload_v1`。
   若某个是 off，**先报告**（列出改哪个文件、改成什么），不要直接改；如果默认就是 on，就说明清楚。
5. 顺手核对（只报告，不改代码）：`POST /v1/tasks/<built-in function id>/actions` 的 `cancel`/`retry` 上游引擎到底有没有能力（`web_server.py` 里搜 tasks 的动作/取消），
   有就说明"可以接、需要谁批"，没有就维持 501。

## 验证
- `packaging/test_watch_gateway.py`、`packaging/test_watch_capabilities.py`、`packaging/test_route_wiring.py` 三个文件后台跑、贴原始输出（末 10 行）。
- 报告写 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/report_S4.md`：逐条"改了什么/怎么验/遗留"。
