# K3.1 控制面 · GOAL

```text
GOAL：完成 JARVIS K3.1 事件-轮次控制面全量 MVP（本会话只做这一件事）。

开工前必须按顺序读：
1) docs/goals/K3_1_CONTROL_PLANE_HANDOFF.md 顶部「0. 当前交接」
2) docs/goals/K3_1_CONTROL_PLANE_PLAN.md
3) docs/goals/K3_1_DEVELOPMENT_MAP.md

硬规则：
- 每个小步骤开工前、做完后、上下文压缩前：先更新 HANDOFF 顶部并立即回读；聊天里贴说明不算交接。
- 只做本任务文件；其它并行 JARVIS 任务不跟、不改、不合并。
  撞车按 PLAN「6. 撞车处理」：停写 → 记 HANDOFF → 能绕则绕 → 不能绕问 Sir。
- 完成标准、阶段、验收命令、文件边界全部以 PLAN 为准。

交付：按 PLAN 的 STEP-0～STEP-8 做到全量 MVP；每个 STEP 必须有测试或验收证据和 commit；
最后部署 work/mac-local，并更新 HANDOFF 顶部。
```
