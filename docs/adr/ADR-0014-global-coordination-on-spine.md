# ADR-0014 控制面登记：全局协调挂在事实日志之上，Session 账本独立成库

状态：Proposed（P0 待主脑审阅合入）
日期：2026-11-22

## 上下文

JARVIS 需要一张全局视图：哪些 Session 在跑、彼此依赖、谁占了文件/资源租约、哪个决策来自哪次
规划。`spine` 已经是“事件 + 投影”的控制面事实日志，语义上正是这些概念的家。但 D9 实测：
`spine.Store.commit` 在 `BEGIN IMMEDIATE` 内比对 `MAX(seq)` 与内存视图，多进程共写必抛
`fact log changed under the writer`，而生产有四个服务进程同写一个数据根。

## 决定

1. **语义上**：Session 账本、全局视图、依赖边、租约、黑板都属于控制面登记，不派发重复单——
   登记与派发分离（登记只记录事实，执行仍由原执行面决定）。
2. **存储上**：Session 账本**不写进** spine 事实日志。它落独立库 `DATA/state/session/session.db`，
   由 `packaging/ledger_base.EventLedger` 提供同构的“只追加事件 + 同事务投影 + 多进程安全”
   语义（00 §九 M1）。coord（P4/P6）、items（P5）、acceptance（P4）同样各用独立库。
3. 跨进程写 spine 时，一律经 `packaging/spine_writer.commit`（文件锁 + 按磁盘最新 seq 重放 +
   有界重试），不再直接调 `store.commit`（P1 起接线）。
4. 需要“全机只有一个在跑”的后台工作用文件锁，不用内存标志。

## 后果

- 控制面读模型分散在多个库：全局视图必须按 Session id 聚合，不假设单库 join 能覆盖一切。
- 回滚只还原代码与配置，不还原这些新库；它们独立于旧代码，留着不影响旧路径。
- 任何“为了省一张表”而把控制面写进 spine 的做法都被本 ADR 否决。
