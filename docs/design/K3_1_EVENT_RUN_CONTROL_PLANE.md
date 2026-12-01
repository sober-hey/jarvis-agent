# K3.1 事件-轮次控制面（Event/Run Control Plane）

状态：DRAFT / 实现中  
日期：2026-11-14  
决策人：Sir  
代码分支：`feature/k3.1-control-plane`

## 1. 目标

JARVIS 已经有 TaskPool、K0、Company、Delegation、对话车道等多套执行面，但没有一套统一的
控制面：事件没有统一身份，规则不是数据，轮次不能跨执行面追踪，卡片/审批分散在多个账本，
没有一条 `why` 能看完整因果链。

K3.1 的目标是补这一层控制面，不重写现有执行器：

```text
事件源 → 统一事件 → 规则匹配 → 统一 run → 现有执行后端 → 统一回执 → 卡片/下一事件
```

非目标：

- 不替换 TaskPool / K0 / Company / Delegation / 对话车道；
- 不引入 Node/TypeScript 运行时依赖；
- 不把事件正文拼进提示词；
- 不改变 K0 是唯一系统副作用通道的定位；
- 不把 `mind.db` 改成可变任务库。

## 2. 所有者决策（2026-11-14）

- 交付范围：**全量 K3.1 MVP**，不是只做一条切片。
- 代码位置：`code/` 新分支开发，验收后部署到 `work/mac-local`。
- 自主级别：**全自动，不向 Sir 发执行审批卡**。K1 自审、红队、沙箱、K0 能力目录等机器
  安全机制保留；只保留全局紧急停止开关和逐规则停用开关，不作为审批闸门。
- K0 macOS：**接 Seatbelt**，Mac 开发机可执行 K0；Linux 生产继续 bwrap。

> 说明：全自动不等于无边界。K3.1 仍不允许事件决定 backend/cwd/access；这些只由规则决定。
> 机器安全机制仍然生效，防止模型/外部文本直接把系统带偏。

## 3. 总体架构

```text
事件源
  senses / imessage / email / web / socket / webhook / cron
  upstream_watch / health_scheduler / task events / k0 events / company events
        │
        │ EventInput {source, key, type, subject, summary, detail, link, hops}
        ▼
┌──────────────────────────────────────────────────────────────┐
│ K3.1 控制面（src/jarvis/spine + packaging/spine_runtime）    │
│                                                              │
│  events      统一事件，UNIQUE(source, key)，永不静默丢弃      │
│  rules       规则数据，热加载，坏规则保留旧版                 │
│  runs        统一轮次，lease/heartbeat/attempt/backoff        │
│  receipts    统一回执，事务内生效                             │
│  cards       统一问题/审批/通知收件箱                         │
│  why         跨账本因果链                                     │
└───────────────┬──────────────────────────────────────────────┘
                │ backend adapter
   ┌────────────┼──────────────┬──────────────┬──────────────┐
   ▼            ▼              ▼              ▼
  K0          TaskPool       Company        Delegation
 短工具      长 Agent 任务   多步 CEO       并行研究
   │            │              │              │
   └────────────┴──────────────┴──────────────┘
                │ receipts
                ▼
          mind.db（认知投影）
```

控制面与执行面分离：

- 控制面只决定“这条事件该不该派、派给谁、用什么规则、下一轮什么时候跑、卡片怎么回答”；
- 执行面保留自己的状态机和账本；控制面只保存 `backend_ref` 和镜像状态；
- `why` 通过 `run_id` 把控制面与执行面账本串起来，不合并物理数据库。

## 4. 数据模型

### 4.1 events

```sql
CREATE TABLE events (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  source      TEXT NOT NULL,
  key         TEXT NOT NULL,
  type        TEXT NOT NULL,
  subject     TEXT NOT NULL DEFAULT '',
  summary     TEXT NOT NULL DEFAULT '',
  detail      TEXT NOT NULL DEFAULT '',
  link        TEXT NOT NULL DEFAULT '',
  hops        INTEGER NOT NULL DEFAULT 0,
  state       TEXT NOT NULL DEFAULT 'pending',  -- pending|routed|done|skipped|dead
  received_at TEXT NOT NULL,
  UNIQUE(source, key)
);
```

规则：

- `source + key` 永久唯一；重复事件返回原事件，不重复派发。
- `hops > 8`：记录为 `dead`，不再派发，写一条通知事件。
- 事件正文只作为资料；`subject` 只允许标识符字符，`link` 只允许 ASCII URL。
- 事件不能携带 `backend/cwd/access/agent`；出现即拒收。

### 4.2 rules

`rules` 以 JSON 文件为主（`~/.jarvis/spine/rules.json`），启动/修改时校验并写入 `rules`
快照表。`rules` 表保存已生效版本，便于回放。

```json
{
  "name": "upstream-adopt",
  "when": {"source": "github.upstream", "types": ["repo.updated"]},
  "backend": "company",
  "to": "ceo",
  "cwd": "/opt/jarvis/work/upstream",
  "access": "read",
  "skill": "upstream-review",
  "parallel": 1,
  "resume": true,
  "emits": {"source": "jarvis.company", "types": ["task.done"]},
  "maxRunsPerDay": 5,
  "quietHours": "23:00-08:00"
}
```

字段：

| 字段 | 说明 |
|---|---|
| `when.source` | 事件来源 id；`*` 不开放，必须显式登记 |
| `when.types` | 事件类型，支持 `x.*` 和 `*` |
| `when.cron` | 定时规则，与 `source/types` 二选一 |
| `backend` | `k0` / `task` / `company` / `delegation` / `notice` / `dialogue` |
| `to` | 执行器/Agent 名称，由后端解释 |
| `cwd` | 工作目录，必须存在且是允许根 |
| `access` | `read` / `edit` / `full`；后端映射为实际权限 |
| `skill` / `prompt` | 任务说明；事件正文只进 context 文件 |
| `parallel` | 同组并发上限；不写时整条规则一个 lane |
| `resume` | 同一事项下一轮是否接上一轮会话 |
| `emits` | 本规则可以发出的事件来源/类型 |
| `maxRunsPerDay` | 每日最多轮次 |
| `quietHours` | 静默时段；到点只记录不派发 |

规则版本：每次规则文件内容变化生成新版本；已领取的 run 保留旧版本快照。

### 4.3 runs

```sql
CREATE TABLE runs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  rule         TEXT NOT NULL,
  rule_version INTEGER NOT NULL,
  lane         TEXT NOT NULL DEFAULT '',
  state        TEXT NOT NULL,
  backend      TEXT NOT NULL,
  backend_ref  TEXT,
  session      TEXT,
  attempts     INTEGER NOT NULL DEFAULT 0,
  not_before   TEXT,
  lease_owner  TEXT,
  lease_until  TEXT,
  hops         INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT NOT NULL,
  started_at   TEXT,
  finished_at  TEXT,
  summary      TEXT NOT NULL DEFAULT '',
  error        TEXT
);
```

状态机：

```text
queued → claimed → running → waiting_input → reviewing → done
                  ↘ failed / cancelled / unknown
waiting_input → queued（回答后，接原会话）
```

约束：

- 同一 `rule + lane` 同时最多一个 `claimed/running/waiting_input` 轮次；
- `claim` 发租约（默认 300s），心跳续租；租约过期 → `unknown`，不自动重放；
- 同一 run 重复 `claim` 返回同一 token，不重复派；
- 失败最多 3 次（可按规则配置），指数退避；
- 终态不可重开；要再做用新事件或手动 `run`。

### 4.4 receipts

```sql
CREATE TABLE receipts (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id       INTEGER NOT NULL,
  attempt      INTEGER NOT NULL,
  outcome      TEXT NOT NULL,  -- done|failed|unknown|cancelled
  summary      TEXT NOT NULL DEFAULT '',
  error        TEXT,
  ask_json     TEXT,
  notice_json  TEXT,
  resolve_json TEXT,
  later_json   TEXT,
  events_json  TEXT,
  usage_json   TEXT,
  created_at   TEXT NOT NULL,
  UNIQUE(run_id, attempt)
);
```

回执在一个事务里：写 receipt、改 run 状态、开/结卡片、写下一轮事件；任何一步失败回滚。

### 4.5 cards

```sql
CREATE TABLE cards (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id       INTEGER,
  rule         TEXT NOT NULL DEFAULT '',
  lane         TEXT NOT NULL DEFAULT '',
  kind         TEXT NOT NULL,  -- question|approval|notice
  title        TEXT NOT NULL,
  text         TEXT NOT NULL,
  options_json TEXT NOT NULL DEFAULT '[]',
  recommend    INTEGER,
  about        TEXT NOT NULL DEFAULT '',
  state        TEXT NOT NULL DEFAULT 'open',  -- open|decided|done|closed
  answer_event INTEGER,
  answered_by  TEXT,
  answered_at  TEXT,
  created_at   TEXT NOT NULL
);
```

- 一张卡只能答一次；重复回答/过期回答拒绝。
- `ask` → `waiting_input`；回答 → 同一个 run、同一个 lane、`revision+1`、接原 session。
- `notice` 是 FYI，不需要回答；`approval` 仍可作为人类可读状态，但全自动模式下不作为执行前置条件。

### 4.6 run_links

```sql
CREATE TABLE run_links (
  run_id      INTEGER NOT NULL,
  backend     TEXT NOT NULL,
  backend_ref TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  PRIMARY KEY (run_id, backend, backend_ref)
);
```

用于跨账本 `why`：`run_id` ↔ `task_id` / `k0_job_id` / `company_task_id` / `delegation_run_id`。

## 5. 纯函数内核

`decide(view, input, now, rules)` 只产生事实，不做 IO：

```python
def decide(view, input, now, rules):
    # 1. parse/validate event
    # 2. dedupe by source+key
    # 3. hops > 8 -> dead + notice
    # 4. match rules (source+types / cron)
    # 5. enqueue/coalesce runs
    # 6. claim/finish/answer/tick 由 input.type 分支
    return facts, value
```

约束：

- 不读系统时钟、不取随机数、不读环境/文件；
- 时间、规则、密钥、请求由外壳传入；
- `evolve` 独占投影写入，`commit` 独占事实追加；
- 事实日志可重放，投影可重建；
- 同一输入永远得到同样结果。

## 6. 后端适配

| backend | 适配器 | 执行器 | 状态映射 |
|---|---|---|---|
| `k0` | `packaging/spine_k0_backend.py` | `K0TaskService` / `TaskRunner` | PENDING→queued / RUNNING→running / REVIEWING→reviewing / SUCCEEDED→done / FAILED→failed / CANCELED→cancelled / UNKNOWN→unknown |
| `task` | `packaging/spine_task_backend.py` | `TaskPool` / `TaskLedger` | queued/running/waiting_sir/done/failed/cancelled |
| `company` | `packaging/spine_company_backend.py` | `CompanyService` | triage/planning/running/review/done/failed |
| `delegation` | `packaging/spine_delegation_backend.py` | `DelegationService` | run status |
| `notice` | `packaging/spine_notice_backend.py` | `outreach` | 无 run，直接卡片/通知 |
| `dialogue` | 不建 run | `ConversationWorker` | 直接回复 |

后端幂等：创建时用 `origin_ref=run_id`；重复 enqueue 返回同一个 backend job。
后端状态是权威；控制面只镜像，不覆盖后端终态。

## 7. 卡片与恢复

- 统一 `cards` 表；`approval_view` 增加 `spine` 源，合并 tool_policy / K1 / spend /
  task waiting_sir / mind questions。
- 通道：邮件（默认，`mail_bridge` 一行回复）、移动审批（`mobile_approval_bridge`）、
  Web/桌面（后续）。
- Agent 中途提问：TaskPool 读 `result.md` 末尾的 `ask` JSON → `waiting_input` → 卡片；
  回答 → `TaskLedger.bump_revision` + 同一 `session_id` → `run_oneshot(resume=...)`。
- 进程在 `waiting_input` 时退出，零 Token 等待；重启后卡片仍在。
- 一张卡只答一次；回答事件带 `card_id` 和 `run_id`，重复/过期拒绝。

## 8. why

```text
jarvis why <run_id>
  事件: source / type / key / hops
  规则: name / version
  轮次: state / backend / attempts / lease
  执行: backend_ref + 状态
  回执: outcome / summary / error / usage
  卡片: id / state / answer
  关联: emitted events / next runs
```

实现：`packaging/spine_why.py` 按 `run_id` 查询 spine + task-ledger + k0 + company +
delegation，输出统一 JSON/文本。

## 9. 全自动模式的安全边界

所有者决定：不向 Sir 发执行审批卡。因此：

- **事件不能决定 backend/cwd/access**；只由规则决定；
- 规则文件是可信配置；事件正文只进 context 文件，不进提示词；
- K0 仍是唯一系统副作用通道；`task/delegation/company` 只能在沙箱工作目录内读写；
- K1 自审、红队、沙箱、能力目录保留；
- 全局 `JARVIS_SPINE_MODE=off|shadow|on`；`off` 立刻停止新派发；
- 每条规则 `enabled=false` 可单独停用；
- 所有 run/receipt/card 可追溯；全自动不等于无记录。

## 10. 测试与验收

### 10.1 单元/行为

- 事件：重复 source+key 只收一次；hops 8/9；非法 subject/link/字段拒收；
- 规则：source/types/cron 匹配；坏规则保留旧版本；暂停/静默时段；
- run：同组/lane 不双领；重复 claim 同 token；租约过期 → unknown；终态不可重开；
- 回执：ask/notice/resolve/later/events 原子生效；重复回执幂等；
- 卡片：一卡一答；回答后同 lane 新 run；错误/过期回答拒绝；
- 后端：enqueue 幂等；状态映射；后端终态不被覆盖。

### 10.2 故障注入

- 20,000 步模拟：丢失、重复、重启、离线、通道失败、时钟偏移；
- 200 次 SIGKILL：每个状态至少杀一次；已确认事件/回执不丢；
- 投影重放 == 当前投影；日志 seq 连续；
- SQLite 锁/忙：有界重试，不静默丢。

### 10.3 真实链路

1. GitHub upstream 更新 → CEO 评估（首条）；
2. 邮件/网页长任务 → TaskPool → ask → 邮件回答 → 同 session 继续；
3. K0 `df -h`（Seatbelt）→ 结果回 mind；
4. Company 多步任务 → 红队 → 交付；
5. Delegation 并行研究 → 结果事件。

## 11. 迁移

1. `JARVIS_SPINE_MODE=shadow`：只记录事件/规则/影子 run，不派发；对比现有路径。
2. 开启一条低风险规则（upstream）→ 观察 → 再开 task/k0。
3. 老调度器保留为事件源；确认无回退后逐条停用。
4. 旧 K3 `event_dedup` 内容哈希 TTL 退役，统一 `source+key`。

## 12. 代码布局

```text
src/jarvis/spine/
  __init__.py
  model.py        # Event/Rule/Run/Receipt/Card dataclasses & enums
  schema.py       # SQLite DDL / migrations
  store.py        # fact log + projection
  decide.py       # pure decision functions
  service.py      # runtime orchestration (claim/lease/tick)
packaging/
  spine_runtime.py       # daemon wiring
  spine_k0_backend.py
  spine_task_backend.py
  spine_company_backend.py
  spine_delegation_backend.py
  spine_notice_backend.py
  spine_why.py
tests/unit/
  test_spine_model.py
  test_spine_decide.py
  test_spine_store.py
  test_spine_cards.py
  test_spine_backends.py
```
