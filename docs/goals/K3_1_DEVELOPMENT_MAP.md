# K3.1 控制面 · 开发地图（Development Map）

> 目的：一眼看清 K3.1 有哪些部件、谁依赖谁、哪些文件是本任务的、哪些是共享热文件。
> 状态与下一步以 `docs/goals/K3_1_CONTROL_PLANE_HANDOFF.md` 顶部为准。

## 1. 部件图

```text
事件源
  senses / imessage / email / web / socket / webhook / cron
  upstream_watch / health_scheduler / task events / k0 events / company events
        │
        ▼
┌─────────────────────────────────────────────────────────────┐
│ 控制面（本任务）                                            │
│                                                             │
│  spine.model     Event / Rule / Run / Receipt / Card         │
│  spine.store     SQLite fact log + 投影重建                  │
│  spine.decide    纯函数：事件→规则→run，claim/finish/answer  │
│  spine.service   claim/lease/tick/后端编排（STEP-7）         │
│                                                             │
│  spine_task_backend      → TaskPool                         │
│  spine_k0_backend        → K0                               │
│  spine_company_backend   → Company                          │
│  spine_delegation_backend→ Delegation                       │
│  spine_notice_backend    → outreach                         │
│  spine_cards             → 邮件/移动/Web 卡片               │
│  spine_why               → 跨账本 why                       │
│  spine_runtime           → daemon 接线                      │
└───────────────┬─────────────────────────────────────────────┘
                │ backend_ref / run_id
   ┌────────────┼──────────────┬──────────────┬──────────────┐
   ▼            ▼              ▼              ▼
  K0          TaskPool       Company        Delegation
 短工具      长 Agent 任务   多步 CEO       并行研究
```

## 2. 部件状态

| 部件 | 文件 | 状态 | 依赖 | 验收 |
|---|---|---|---|---|
| 控制面核心 | `src/jarvis/spine/{model,store,decide}.py` | **已落地** | 无 | 12 unit passed |
| macOS K0 沙箱 | `packaging/seatbelt_sandbox.py` | **已落地** | `mac_sandbox.py` | 2 passed；K0 echo SUCCEEDED；目录外写入被拒 |
| TaskPool 后端 | `packaging/spine_task_backend.py` | **已落地** | task_workers/task_ledger | 5 tests passed；幂等 enqueue / 状态映射 |
| 卡片/ask/session | `packaging/spine_cards.py` + task_ledger/task_workers 最小改动 | **已落地（核心）** | TaskPool 后端 | 5+1 tests passed；ask→waiting→release；resume 透传 |
| K0 后端 | `packaging/spine_k0_backend.py` | **已落地** | K0TaskService | 4 tests passed；固定 rule params；Seatbelt 实跑 |
| Company 后端 | `packaging/spine_company_backend.py` | **已落地** | CompanyService | 4 tests passed；origin 幂等；状态映射 |
| Company 事件源 | `packaging/spine_upstream_source.py` | **已落地** | upstream_watch | 4 tests passed；queue→repo.updated |
| Delegation 后端 | `packaging/spine_delegation_backend.py` | **已落地** | DelegationService | 4 tests passed；标记幂等；run.json 映射 |
| 统一卡片 | `packaging/spine_cards.py` + `spine_card_delivery.py` + `spine_mail_inbound.py` | **已落地** | 邮件 outbox / IMAP / CLI | 一卡一答；2+2+3 tests；`jarvis card list/answer` |
| `why` | `packaging/spine_why.py` | **已落地** | 四个账本 | 2 tests passed；spine + task/k0/company/delegation |
| Runtime 接线 | `packaging/spine_runtime.py` + daemon | **已部署（on）** | 上述全部 | off/shadow/on；6 tests；daemon 5s tick；规则热更新 |
| `why` CLI | `packaging/spine_cli.py` + `jarvis why` | **已落地** | spine 账本 | 2 tests；跨账本 |
| 故障注入 | `scripts/spine_sim.py` + `docs/goals/K3_1_FAULT_EVIDENCE.md` | **已落地** | fact log | 20k 步 + 200 崩溃；integrity=true |
| 部署 | `etc/company-supervisor.toml`（生产） | **已切 `on`** | daemon | backup；K0 + TaskPool run17 + Company run19 + upstream run22 + Delegation run28 + 邮件自环成功 |

## 3. 依赖顺序

```text
STEP-0 核心 + Seatbelt（done）
  → STEP-1 TaskPool 后端
  → STEP-2 卡片/ask/session
  → STEP-3 K0 后端
  → STEP-4 Company 后端
  → STEP-5 Delegation 后端
  → STEP-6 why
  → STEP-7 runtime 接线
  → STEP-8 故障注入 + 切换 + 部署
```

STEP-3 可与 STEP-2 并行（不同文件），但同一文件同一时刻只有一个写者。
STEP-4/5 依赖 STEP-2 的卡片/回执格式；不要在格式未定时抢跑。

## 4. 文件所有权

### 本任务（mine）

```text
src/jarvis/spine/**
packaging/seatbelt_sandbox.py
packaging/test_seatbelt_sandbox.py
packaging/spine_*.py
tests/unit/test_spine_*.py
docs/goals/K3_1_*
docs/design/K3_1_EVENT_RUN_CONTROL_PLANE.md
```

### 共享热文件（改前登记）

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

### 禁止

```text
voice/**
packaging/coupon_*
packaging/watch_gateway.py
packaging/recording_upload.py
其它并行任务的分支/worktree/未提交改动
凭据、密钥、个人数据、生产库
```

## 5. 与其它并行任务的关系

- 本会话只拥有「K3.1 控制面」；其它任务（语音/Moss/coupon/watch/recording 等）不跟、不改、不合并。
- 共享文件撞车：停写 → 写 HANDOFF 撞车备忘 → 能绕则绕 → 不能绕问 Sir。
- 不把别的任务的改动带进本分支；不把本任务的改动塞进别的分支。
- 部署前先确认目标 `work/mac-local` 没有他人未提交改动；有则先记录并等 Sir 判。
