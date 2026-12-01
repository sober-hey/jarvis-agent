# K3.1 控制面 · 交接（Handoff）

> **本文件是唯一交接入口。** 每次小步骤开工前、做完后、上下文压缩前，必须先更新本页
> 「0. 当前交接」并立即回读；聊天里贴说明不算交接。

## 0. 当前交接

- 更新时间：2026-11-14 16:25 +08:00
- 任务：JARVIS K3.1 事件-轮次控制面（全量 MVP）
- 分支：`feature/k3.1-control-plane`（基线：`work/mac-local`，不是旧的 `code/`）
- 当前步骤：**K3.1 控制面 MVP 完成：K0、TaskPool、Company、Delegation、真实 upstream 队列、真实邮件自环全部跑通**
- 最近功能提交：`6927dacf fix(why): derive delegation root from deployment`
- 最近文档提交：`f447c8d9 docs(k3.1): point at delegation why fix`
- 本任务文档：`docs/goals/K3_1_CONTROL_PLANE_GOAL.md` / `PLAN.md` / `DEVELOPMENT_MAP.md` / `HANDOFF.md`
- STEP-2 补充完成：
  - 新建 `packaging/spine_card_delivery.py`：把 open card 写成 mail_bridge 的 `outbox/*.eml`，保留 `[JARVIS 卡片 #id]` 主题
  - 新建 `packaging/spine_mail_inbound.py`：Sir 的回信按主题匹配卡片，直接调用 `CardService.answer`，不走聊天兜底
  - 新增 `jarvis card list` / `jarvis card answer` CLI
  - 测试：`test_spine_card_delivery.py` 2 passed、`test_spine_mail_inbound.py` 2 passed、`test_spine_cli.py` 3 passed；`packaging/test_mail_bridge.py` 9 passed
- STEP-8 已做：
  - `scripts/spine_sim.py`：20,000 步（10,000 重复、20 次重启）`facts=seq=30001`、`integrity=true`；200 次子进程 `os._exit` 崩溃 `facts=seq=601`、`integrity=true`；证据 `docs/goals/K3_1_FAULT_EVIDENCE.md`
  - K0 后端增加可选 `autorun`，真实 `/bin/df -h` → `spine-0003` SUCCEEDED，`jarvis why 3` 可查
  - TaskPool 低风险 run 17（`t-4c17c455e88f`）：attempt `completed`，`outbound_text=K3.1 TaskPool 验收 OK`，run `done`，`jarvis why 17` 可查
  - Company GitHub upstream run 19（`c-d9b6490ec7c6`）：step 0 `ok`，产出中文采纳评估（部分采纳 + 三条带行号依据 + 风险），Company task `done`，`jarvis why 19` 可查
  - 真实 upstream 队列 run 22（`c-00460b1e0b61`）：队列节点 `k3.1-real-upstream-20261114-4` 自然进入控制面，Company task `done`，队列自动 `finished`（`done: ...`）
  - Delegation 真实生产 run 28（`20261114-161227-4ef9b7`）：detached lane `done`，`exit_code=0`，子任务返回结论；控制面 run `done`
  - 真实邮件往返：独立 163 邮箱 SMTP/IMAP 自环，卡片 `#2` 收到真实回信并 `decided`，`answered_by=owner@example.com`
  - 部署：`/Volumes/扩展硬盘/软件开发/JARVIS/etc/company-supervisor.toml` 已设 `JARVIS_SPINE_MODE=on`、`JARVIS_SPINE_RULES=.../state/spine/rules.json`、`JARVIS_DELEGATION_PROVIDER=custom`；daemon 重启后 heartbeat healthy；备份 `etc/company-supervisor.toml.bak-k3.1-20261114`
- 历史样本（已修复/留档）：
  - run 14（`t-f9a1a0f6e6b1`，task-smoke）：旧失败样本；根因是 `custom` provider 无效 key + review policy 混入被审数据，已由 TaskPool 工单修复；run 17 已 done
  - run 13（`c-94a127febf70`）：旧 Company 红队主机证据失败样本；已由 Company 工单用主机读取 draft 正文+行号修复；run 19 已 done
  - run 12（`c-ab9f2faeaec5`）：dedicated-thread one-shot 修复后已能跑进执行部 step 0，但最终内容校验失败；证明派发/请求竞态已修
  - run 8/9/10：旧 Company 请求/服务竞态样本；已由 adapter 修复并保留审计
- 下一步：K3.1 收口；只剩“Sir 本人 QQ 回信”可选演练（独立邮箱 SMTP/IMAP 自环已通过）
- 阻塞/撞车：无
- 文件锁：本会话只写 PLAN 中「本任务文件」；共享文件改动前必须先登记撞车备忘
- 验收状态：**K3.1 控制面 MVP 完成并部署**；K0、TaskPool、Company、Delegation、真实 upstream 队列、真实邮件自环均通过；`why`、故障注入均通过

## 1. 任务边界

本会话只做 **K3.1 事件-轮次控制面**：

- 事件表、规则表、run 表、receipt、cards、why；
- K0 / TaskPool / Company / Delegation 四个后端适配；
- macOS K0 Seatbelt；
- 全自动模式（不向 Sir 发执行审批卡），保留 K1/红队/沙箱/紧急停止；
- shadow → on 的切换与验收。

不做：

- 不改其它并行任务的业务（语音、Moss、coupon、watch、recording 等）；
- 不重写 TaskPool / K0 / Company / Delegation；
- 不引入 Node 运行时依赖；
- 不把事件正文拼进提示词；
- 不把 `mind.db` 改成可变任务库。

## 2. 文件所有权

### 本任务可写（mine）

- `src/jarvis/spine/**`
- `packaging/seatbelt_sandbox.py`
- `packaging/test_seatbelt_sandbox.py`
- `packaging/spine_*.py`（新建）
- `tests/unit/test_spine_*.py`
- `docs/goals/K3_1_*`
- `docs/design/K3_1_EVENT_RUN_CONTROL_PLANE.md`

### 共享文件（shared，改前必须登记）

- `packaging/k0_tasks_runtime.py`
- `src/jarvis/k0/tasks/runner.py`
- `src/jarvis/k0/tasks/handlers/sandbox_exec.py`
- `packaging/daemon_wiring.py`
- `packaging/task_workers.py`
- `packaging/task_ledger.py`
- `packaging/inner_runtime.py`
- `packaging/company_runner.py`
- `packaging/delegation_lane.py`

共享文件只做**最小接线**；改前在 HANDOFF 顶部写：文件、行段、目的、其它任务是否可能改同一段、回滚点。

### 禁止触碰（off-limits）

- 其它并行任务的分支、worktree、未提交改动；
- `voice/**`、`packaging/coupon_*`、`watch_gateway.py`、`recording_upload.py` 等本任务无关文件；
- 凭据、密钥、个人数据、生产库。

## 3. 撞车处理（硬规则）

发现撞车（同一文件/同一段已被其它任务修改，或 git 冲突）：

1. **立即停写**，不猜、不覆盖、不 rebase 别人的改动。
2. 在 HANDOFF 顶部写「撞车备忘」：文件、行段、我的目的、对方改动、影响、可选绕法。
3. 能绕则绕：优先新增 adapter/extension，不改共享文件。
4. 不能绕且阻塞：写「待 Sir 判」，停在该步，转做不冲突的步骤。
5. 任何情况下不 `git add -A`、不 `git checkout --` 别人的文件、不 `git stash` 别人的工作。

## 4. 交接协议

### 开工前

1. 读 HANDOFF 顶部「0. 当前交接」；
2. 读 PLAN 的当前 STEP 和「文件所有权」；
3. 在 HANDOFF 顶部写：`当前步骤 / 将改文件 / 验收命令 / 撞车风险`；
4. 回读刚写的内容，确认无歧义。

### 做完后

1. 跑该 STEP 的验收命令；
2. 在 HANDOFF 顶部写：`完成 / 测试结果 / commit / 未完成 / 下一步`；
3. 回读。

### 上下文压缩前

1. 先更新 HANDOFF 顶部「0. 当前交接」；
2. 至少写：分支、最近 commit、已完成、未完成、下一步、阻塞、文件锁；
3. 回读后才允许继续。

## 5. 快速恢复

```bash
cd /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local
git branch --show-current
git log -1 --oneline
PYTHONPATH=src:packaging .venv/bin/python -m pytest tests/unit/test_spine_core.py packaging/test_seatbelt_sandbox.py -q
```

## 6. 关键决策

- 基线：`work/mac-local`（`code/` 是 11-10 旧基线，不作为交付）。
- 自主级别：全自动，不向 Sir 发执行审批卡；K1/红队/沙箱保留；`JARVIS_SPINE_MODE=off` 紧急停止。
- K0：macOS 用 Seatbelt，Linux 用 bwrap。
- 首个验收场景：GitHub upstream 更新 → CEO 评估。
