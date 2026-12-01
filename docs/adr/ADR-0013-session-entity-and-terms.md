# ADR-0013 Session 实体与统一术语

状态：Proposed（P0 待主脑审阅合入）
日期：2026-11-22

## 上下文

仓库里“session”至少有三种旧含义：网页/语音时间线对应的技术会话（`engine-home/state.db`
的 `sessions` 行）、任务引擎的一次执行会话、以及内部快照/线程级命名。名称重叠让“这条消息属于
哪个交付目标”无法表达，也让归属、归档、依赖这些控制面概念无处落脚。

## 决定

1. **`Session` 只指需求意义上的交付目标**：一个 Session 有目标、交付物、kind、状态、重要/
   紧急度，由 `session.db` 的 `sessions` 行表示（P1 交付）。
2. 旧含义一律改名，不再用裸 `session` 指代：
   - 时间线技术会话 → `timeline`（`chat_launcher.timeline_identity` 返回的技术段）。
   - 任务引擎执行会话 → `run` / `task`（沿用 spine 的 `runs`）。
   - 内部快照/线程命名 → 用 `snapshot`、`thread` 明说。
3. 允许的复合标识符：`session_id`、`session_registry`、`session_router`、`session_context`、
   `session_lifecycle`、`session_summary`、`session_events`、`session_links`、`session_refs`、
   `session_search`、`session_upkeep`、`parent_session_id` 等（见 `scripts/check_terms.py`
   的 `ALLOWED_SESSION_TOKENS`）。
4. 新增第四种含义的名字（如 `timeline_session`、`thread_session`、`session_snapshot`）
   由 `scripts/check_terms.py` 报出，必须先补术语表与白名单才允许合入。

## 后果

- 旧代码不需要一次性改名；但**新增**代码必须遵守本表，静态检查在 CI/本地脚本把关。
- 对外文案里的“会话”保持中文习惯用法，不受本 ADR 约束（本 ADR 只管标识符与表名）。
- 术语冲突时以本 ADR 与 00 总则 §4.2 的编号前缀为准。
