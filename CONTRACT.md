# Watch 审批桥合同（冻结版）

- 版本：`watch-approvals-v1`
- 适用：Watch/手机只读查看并通过/拒绝待处理审批；本合同不授权客户端决定风险、平台或执行策略。
- 代码基线：生产 `mac-local` 提交 `72236e85`；实现只在独立 worktree `watch-approvals-20261106`，不改生产工作树、不部署、不重启。
- 身份：所有受保护路由使用现有 `DeviceStore.authenticate(Bearer)`；设备状态、撤销、token ledger 仍由 `DeviceStore` 权威决定。客户端提交的 `platform`、`risk`、`kind`、`allowed_actions` 均不作为授权依据。
- 强认证：既有 tool-policy 高风险强认证/拒绝语义保持；Watch 只可提交服务端已计算的动作。受限制项返回 `requires_strong_auth=true` 与 `allowed_actions=[]` 或仅 `details.handoff_required=true`，不得由 Watch 降级或代签。
- 凭证边界：不伪造或接受邮件凭证；HTTP 身份仅来自已配对 DeviceStore 设备。服务端日志与 JSON 不含 token、密码、邮件凭证或原始秘密参数。

## 资源类型（严格分 kind）

1. `execution_approval`：现有执行前 `tool_policy` approval request，id 为严格原样 `apr-[0-9a-f]{32}`。通过必须复用真实 `tool_policy.approve_pending`/`ToolRouter.approve` 路径，包含真实 claim、结果落盘、任务恢复语义；`unknown` 只读查询，不重发、不转 done。
2. `waiting_sir`：现有后台任务账本停在 `waiting_sir`，id 为严格原样 `t-[0-9a-f]{12}`。放行/重做/取消必须复用 `task_workers.sir_confirm_task`；不得把任务 id 送进 `tool_policy`，不得把 approval id 送进任务池。`unknown` 结果不能通过放行变成 done。

服务端绝不按客户端 `kind` 路由：从 id 形状与服务端账本查出的类型交叉核验，跨 kind 查询返回 unknown/404，不尝试另一个账本。

## HTTP 路由

受保护（现有 DeviceStore）：

- `GET /v1/mobile-approvals`：列表。服务端权威投影 execution_approval 与 waiting_sir；默认只返回可安全显示的摘要，不泄露原始 args、正文、token、凭证。可选 `kind=execution_approval|waiting_sir`、`status=` 严格白名单过滤；未知值 `400 invalid_request`。
- `GET /v1/mobile-approvals/{approval_id}`：详情。`approval_id` 必须逐字匹配严格 id 正则，禁止 URL 解码后修复/规范化；`apr-...` 只查 tool_policy，`t-...` 只查 task ledger。不存在/跨 kind `404 not_found`。
- `POST /v1/mobile-approvals/{approval_id}/decision`：决定。JSON 严格为 `{"request_id": string, "decision": "approve"|"reject", "revision": integer, "digest": "sha256:<64 lowercase hex>"}`；revision/digest 必须逐字匹配详情的服务端当前值，旧值 `409 stale_revision_or_digest`。请求载荷绑定为规范 JSON 摘要，不能靠 id 覆盖异载荷。
- `GET /v1/mobile-approval-decisions/{request_id}`：回执查询。request_id 严格校验；只查服务端桥账本，不重发、不执行。

建议响应状态码：`200` 查询/已完成幂等回执；`202` 首次决定已接受并进入既有执行/任务语义；`400` 形状、query、id、decision 非法；`401` DeviceStore token 缺失/错误；`403` 设备已撤销、强认证/受限 handoff 或不允许动作；`404` unknown/跨 kind；`409` 同 request_id 异载荷冲突、旧 revision/digest、重复竞态冲突；`410` 过期；`429` 现有 rate limit；`502/504` 上游失败/超时只作桥状态，不自动重发；`503` DeviceStore 不可用或审批依赖不可用。

## JSON 投影（字段固定）

每个 approval/resource 至少含：

```json
{
  "kind": "execution_approval",
  "id": "apr-0123456789abcdef0123456789abcdef",
  "revision": 1,
  "digest": "sha256:...",
  "summary": "执行前审批：允许一次运行某工具",
  "details": {"tool": "...", "target": "...", "handoff_required": false},
  "status": "pending",
  "expires_at": "2026-11-06T12:00:00Z",
  "allowed_actions": ["approve", "reject"],
  "requires_strong_auth": false,
  "receipt": null
}
```

- execution approval 的 `revision` 从记录的绑定/创建版本推导；`digest` 是服务端绑定摘要（至少覆盖 id/tool/args_sha256/target/risk/grant_options/policy_sha256/expiry）。
- waiting_sir 的 `revision` 是 task ledger 当前 revision；`digest` 是当前 revision/状态/原因/结果摘要的服务端哈希；`details.handoff_required` 用于 redteam/review/unknown 等受限项。
- `status` 只允许服务端映射值：`pending|executing|executed|rejected|expired|waiting_sir|queued|running|done|failed|cancelled|unknown|conflict`。
- `receipt` 为桥账本回执：`request_id`、`decision`、`status`、`kind`、`id`、`revision`、`digest`、`accepted_at`、`completed_at`、`effect`、`error_code`；未知结果保留 `status=unknown`，`effect` 不猜成功。
- `allowed_actions` 必须由服务端当前状态、revision、digest、强认证和既有语义计算；客户端传入同名字段一律拒绝或忽略，推荐严格拒绝。

## 幂等与并发

- `request_id + payload_digest` 是唯一决定键；同 request_id 同 payload（规范化后）重复 POST 返回同一回执，不重复 claim、执行、resume 或发送。
- 同 request_id 异 payload 返回 `409 request_id_payload_conflict`，不覆盖原决定、不执行。
- 桥在持久化 request 记录后才调用既有执行语义；决定期间崩溃/依赖超时的效果未知，回执必须 `unknown`/`conflict`，后续只能查询或由既有账本对账，不能新建 request_id 重发。
- 过期、旧 revision、旧 digest、撤销设备拒绝；查询仍可读可追踪（权限允许），不重发。
- 双击/多进程竞争：文件锁或 SQLite 写事务覆盖读-判-写；恰好一个请求可进入既有 claim/resume，其他返回同回执或 `409`。不以客户端时间或 platform 判定。

## 两类动作语义

- `execution_approval approve`：调用 `tool_policy.approve_pending(..., decided_by="watch:<device_id>")`，由真实 Router claim/执行/`finish` 结果落盘。claim 返回 replay/unknown/rejected/expired 时原样映射；unknown 绝不重发或 done。reject 只调用现有 `ToolPolicy.reject`，不执行。
- `waiting_sir approve`：仅调用 `task_workers.sir_confirm_task("release", id)`；它只交付已落盘的当前 revision 结果，不重跑，且 delivery unknown 保持 waiting_sir。`reject` 映射为既有 cancel/或安全关闭语义，不能把 unknown 结果当完成。`redo` 不在首版 HTTP decision 白名单中，避免客户端把 approve/reject 混同任务恢复；如后续开放必须单独版本化。

## 身份与审计

- 设备身份来源：现有 `DeviceStore` 的 bearer token → `device_id`、`kind`、撤销状态；服务端不信客户端 `platform`/`risk`/`device_id`。
- 审计只落 `request_id`、kind/id、payload digest、设备 id、服务端状态、错误码及时间；不落 token、密码、邮件凭证、原始 args/正文。
- 首版不接受 email/review mail credential 作为 HTTP 字段；邮件通道仍由既有 `k1_approval_bridge` 自己处理。

## 例子

### execution approval pending

```http
GET /v1/mobile-approvals/apr-0123456789abcdef0123456789abcdef
Authorization: Bearer <DeviceStore token>
```

```json
{"kind":"execution_approval","id":"apr-0123456789abcdef0123456789abcdef","revision":1,"digest":"sha256:abc...","summary":"执行前审批：允许一次运行工具","details":{"tool":"shell","target":"scratch","handoff_required":false},"status":"pending","expires_at":"2026-11-06T12:00:00Z","allowed_actions":["approve","reject"],"requires_strong_auth":false,"receipt":null}
```

### waiting_sir restricted

```json
{"kind":"waiting_sir","id":"t-0123456789ab","revision":3,"digest":"sha256:def...","summary":"后台任务等待 Sir 处理","details":{"reason":"unknown","handoff_required":true},"status":"waiting_sir","expires_at":null,"allowed_actions":[],"requires_strong_auth":true,"receipt":null}
```

### decision and idempotent receipt

```http
POST /v1/mobile-approvals/apr-0123456789abcdef0123456789abcdef/decision
Authorization: Bearer <DeviceStore token>
Content-Type: application/json

{"request_id":"watch-req-01","decision":"reject","revision":1,"digest":"sha256:<64 lowercase hex>"}
```

首次可返回 `202`；重复相同 body 返回 `200` 同一 receipt；相同 request_id 改 decision 返回 `409`。撤销设备 `401/403`，旧 revision/digest `409`，过期 `410`，结果未知 `200` 查询但 `allowed_actions=[]`。`execution_approval` 的 Watch approve 通过既有 operator/router 路径，并携带服务端记录的 expected-binding CAS；CAS 不匹配安全返回 `409 approval_changed`，不得在 detail 后批准更新后的任务。Watch 仅可直接 reject 仍为 pending 且 binding 未变化的项。

## 版本闸

本文件在实现前冻结。任何字段、状态、路由、id 正则、动作、unknown/幂等/强认证语义变更必须提升合同版本并新增迁移/测试；本首版不改 `tool_policy.py`、`task_workers.py` 安全语义，仅通过适配器与必要的 `watch_gateway.py` 路由钩子接入。
