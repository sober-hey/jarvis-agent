# K3.1 控制面 · 开发方案（Plan）

> 这是本任务的唯一开发方案。GOAL 只引用本文件；所有阶段、文件、验收、撞车规则都在这里。
> 交接状态见 `docs/goals/K3_1_CONTROL_PLANE_HANDOFF.md`。

## 1. 任务目标

在 `work/mac-local` 的 `feature/k3.1-control-plane` 分支上，完成 **JARVIS K3.1 事件-轮次控制面全量 MVP**：

```text
事件源 → 统一事件 → 规则匹配 → 统一 run → 现有执行后端 → 统一回执 → 卡片/下一事件
```

控制面负责：事件身份、规则、run 状态、租约、回执、卡片、`why`、hop、预算/静默时段。
执行面保留：K0、TaskPool、Company、Delegation、对话车道。**不重写执行面。**

## 2. 已锁定的决策

| 项 | 决定 |
|---|---|
| 交付范围 | 全量 K3.1 MVP |
| 基线 | `work/mac-local`（最新生产代码；`code/` 旧基线不作为交付） |
| 分支 | `feature/k3.1-control-plane` |
| 自主级别 | 全自动；不向 Sir 发执行审批卡；K1/红队/沙箱保留；`JARVIS_SPINE_MODE=off` 紧急停止 |
| K0 | macOS Seatbelt；Linux bwrap |
| 首个验收场景 | GitHub upstream 更新 → CEO 评估 |
| 卡片通道 | 邮件优先；移动审批/ Web 作为后续适配 |

## 3. 架构与文件

### 3.1 核心

```text
src/jarvis/spine/
  model.py     Event/Rule/Run/Receipt/Card、状态机、校验
  store.py     SQLite fact log + 投影重建
  decide.py    纯函数 decide(view, input, now, rules)
  service.py   claim/lease/tick/后端编排（STEP-7）
```

### 3.2 适配器（新建）

```text
packaging/spine_task_backend.py
packaging/spine_k0_backend.py
packaging/spine_company_backend.py
packaging/spine_delegation_backend.py
packaging/spine_notice_backend.py
packaging/spine_cards.py
packaging/spine_runtime.py
packaging/spine_why.py
```

### 3.3 共享文件（只做最小接线）

```text
packaging/k0_tasks_runtime.py
src/jarvis/k0/tasks/runner.py
src/jarvis/k0/tasks/handlers/sandbox_exec.py
packaging/daemon_wiring.py
packaging/task_workers.py
packaging/task_ledger.py
packaging/inner_runtime.py
packaging/company_runner.py
packaging/delegation_lane.py
```

## 4. 开发步骤

### STEP-0 控制面核心 + macOS K0 Seatbelt（已完成）

- 交付：
  - `src/jarvis/spine/{model,store,decide}.py`
  - `packaging/seatbelt_sandbox.py` + K0 接线
  - `tests/unit/test_spine_core.py`、`packaging/test_seatbelt_sandbox.py`
- 验收：
  - `PYTHONPATH=src:packaging .venv/bin/python -m pytest tests/unit/test_spine_core.py packaging/test_seatbelt_sandbox.py -q` → 14 passed
  - K0 `/bin/echo` Seatbelt 实跑 SUCCEEDED；目录外写入被拒
- commit：`9fe5a863`

### STEP-1 TaskPool 后端（下一步）

- 新建 `packaging/spine_task_backend.py`：
  - `enqueue(run, rule)` → `task_workers.submit(ledger, identity=run_id, text=rule.prompt/skill, channel="system", metadata={...})`
  - `poll(run)` → `TaskLedger.get(task_id).state` 映射
  - `cancel(run)` → `task_workers.cancel`
  - 幂等：`origin_ref=run_id`，重复 enqueue 返回同一 task_id
- 新建 `tests/unit/test_spine_task_backend.py`：
  - 同一 run 重复 enqueue 不新建 task
  - queued/running/done/failed 映射
  - 取消映射
- 验收：上述测试通过；不修改 `task_workers.py`/`task_ledger.py`（除非 adapter 无法完成，按撞车规则处理）

### STEP-2 卡片、ask、session 续接

- 新建 `packaging/spine_cards.py`：
  - 从 run 的 `ask` 回执创建 card
  - 邮件/移动审批发送适配（先邮件）
  - `answer_card(card_id, answer, by)` → 产生 `card.answered` 事件 → 同一 run/lane 新 run
- 共享文件最小改动：
  - `task_ledger` 增加 `waiting_input` 状态与 `agent_session` 字段
  - `task_workers` 的 EngineExecutor 传 `session_id` 给 `hermes_cli.oneshot.run_oneshot(resume=...)`
  - `task_workers` 解析 `result.md` 末尾 `ask` JSON
- 验收：
  - ask → card open → 回答 → 新 run queued
  - `run_oneshot(resume=...)` 用同一 session 续接
  - 一卡只能答一次；重复/过期拒绝
  - kill -9 在 `waiting_input` 后仍能恢复

### STEP-3 K0 后端

- 新建 `packaging/spine_k0_backend.py`：
  - 规则 `backend=k0`、`params` 固定 → `K0TaskService.thought_request` / `TaskRunner.submit`
  - `origin.request_key=run_id`；job_id 稳定
  - `poll` 映射 PENDING/RUNNING/REVIEWING/SUCCEEDED/FAILED/CANCELED/UNKNOWN
- 验收：
  - `df -h` 规则无模型直接执行
  - 0 个 `isolation_unavailable`（Mac Seatbelt）
  - 事件文字不能改 argv/cwd/access

### STEP-4 Company 后端

- 新建 `packaging/spine_company_backend.py`：
  - run → `CompanyService` / `company_ledger.create_task_once(origin=run_id)`
  - 状态映射 triage/planning/running/review/done/failed
  - 交接 `upstream_watch` 的 queue → 事件
- 验收：
  - GitHub upstream 更新 → CEO triage → company task → 红队 → 验收 → 交付
  - `origin=run_id` 重复不建第二单

### STEP-5 Delegation 后端

- 新建 `packaging/spine_delegation_backend.py`：
  - run → `DelegationService.dispatch`
  - 事件/结果回写 spine
  - 预算、并行 lanes 沿用现有设置
- 验收：
  - 一条研究规则并行 2 lanes；结果作为 receipt 回到 mind
  - 预算耗尽 → failed/skipped，不无限重试

### STEP-6 `why`

- 新建 `packaging/spine_why.py`：
  - 输入 `run_id`，输出事件/规则版本/后端/attempt/回执/卡片/关联事件
  - 跨 `task-ledger.db`、`k0_tasks.sqlite3`、`company.db`、`delegation` 查询
- 验收：
  - 每个完成的 run 都能 `why`
  - 不复制业务正文；只读

### STEP-7 Runtime 接线

- 新建 `packaging/spine_runtime.py`：
  - `JARVIS_SPINE_MODE=off|shadow|on`
  - `ingest_event` / `tick` / `claim` / `finish` / `answer`
  - 规则文件加载、热更新、坏规则保留旧版
  - 预算、静默时段、每日上限
  - 全局 off 开关
- 共享接线：
  - `daemon_wiring` 增加 `spine.tick()`（放在 background 或独立线程）
  - `senses` / `upstream_watch` / `health` / `message` 事件入口
- 验收：
  - shadow 只记录不派发
  - on 后低风险规则真实派发
  - 坏规则不生效，旧规则继续跑

### STEP-8 故障注入、切换、部署

- 20,000 步模拟：丢失、重复、重启、离线、通道失败、时钟偏移
- 200 次 SIGKILL：每个状态至少一次；已确认事实不丢
- 投影重放 == 当前投影；日志 seq 连续
- 部署到 `work/mac-local`（先备份、后重启、验收后保留回滚点）
- 验收：
  - 首个场景 GitHub upstream → CEO 全链路跑通
  - 邮件 ask → 回答 → 同 session 续接
  - K0 `df -h` 成功
  - `why` 可查
  - 无重复派发/卡片双答

## 5. 文件所有权

### 本任务可写

- `src/jarvis/spine/**`
- `packaging/seatbelt_sandbox.py`
- `packaging/test_seatbelt_sandbox.py`
- `packaging/spine_*.py`
- `tests/unit/test_spine_*.py`
- `docs/goals/K3_1_*`
- `docs/design/K3_1_EVENT_RUN_CONTROL_PLANE.md`

### 共享文件（改前登记）

见 HANDOFF「2. 文件所有权」。共享文件只做最小接线，不重构、不格式化、不顺手修别的 bug。

### 禁止

- 其它并行任务的分支、worktree、未提交改动；
- `voice/**`、`coupon_*`、`watch_gateway.py`、`recording_upload.py` 等；
- 凭据、密钥、个人数据、生产库。

## 6. 撞车处理

1. 立即停写；不猜、不覆盖、不 rebase 别人的改动。
2. 在 HANDOFF 顶部写「撞车备忘」：文件、行段、我的目的、对方改动、影响、可选绕法。
3. 能绕则绕：新增 adapter/extension，不改共享文件。
4. 不能绕且阻塞：写「待 Sir 判」，停在该步，转做不冲突的步骤。
5. 不 `git add -A`、不 `git checkout --` 别人文件、不 `git stash` 别人工作。
6. 同一文件同一时刻只有一个写者；本会话不并行改同一文件。

## 7. 交接协议（硬规则）

### 开工前

1. 读 `docs/goals/K3_1_CONTROL_PLANE_HANDOFF.md` 顶部「0. 当前交接」；
2. 读本 PLAN 的当前 STEP；
3. 在 HANDOFF 顶部写：`当前步骤 / 将改文件 / 验收命令 / 撞车风险`；
4. 回读确认。

### 做完后

1. 跑 STEP 验收命令；
2. 在 HANDOFF 顶部写：`完成 / 测试结果 / commit / 未完成 / 下一步`；
3. 回读确认。

### 上下文压缩前

1. 先更新 HANDOFF 顶部；
2. 至少写：分支、最近 commit、已完成、未完成、下一步、阻塞、文件锁；
3. 回读后才继续。

> 聊天里贴说明不算交接；必须写到 HANDOFF 顶部。

## 8. 验收与完成定义（DoD）

全部满足才算全量 K3.1 MVP 完成：

- [ ] STEP-0 ~ STEP-8 全部完成并提交
- [ ] TaskPool / K0 / Company / Delegation 四个后端都通
- [ ] ask → 卡片 → 回答 → 同 session 续接
- [ ] K0 macOS Seatbelt 0 个 `isolation_unavailable`
- [ ] `why` 可查每个 run
- [ ] shadow → on 切换可回滚
- [ ] 20k 模拟 + 200 SIGKILL 通过
- [ ] 首个场景 GitHub upstream → CEO 跑通
- [ ] HANDOFF 顶部记录最终状态、commit、部署结果
- [ ] 不改其它并行任务的文件/分支

## 9. 风险

| 风险 | 处理 |
|---|---|
| 共享文件撞车 | 停写、记 HANDOFF、adapter 绕行、问 Sir |
| 全自动误操作 | K1/红队/沙箱保留；`JARVIS_SPINE_MODE=off`；逐规则停用 |
| 双写/双状态 | 后端为权威；spine 只镜像；`origin_ref=run_id` 幂等 |
| 卡片双答 | 一卡一答；重复/过期拒绝 |
| 部署影响线上 | 先备份、shadow、逐条开、保留回滚点 |
| 上下文丢失 | HANDOFF 顶部 + 压缩前更新 + 回读 |
