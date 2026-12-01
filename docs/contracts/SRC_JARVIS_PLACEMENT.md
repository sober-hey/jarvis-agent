# `src/jarvis/` 的定位（金字塔 dedup 第 6 项）

日期：2026-11-13　基线：生产 `f0172356`
性质：**定位文档 + 边界守卫**。本轮不改运行逻辑，只把「哪里是真产品、哪里是冻结草案」写成可执行约束。

## 一、它到底是什么

`src/jarvis/` 是 JARVIS 的**包命名空间**，里面同时住着两种东西：

1. **活接缝（live seam）**——真实产品路径用到的模块；
2. **冻结草案（draft）**——早期 K0/K1 设计留下的实现，模块自己声明了
   `DRAFT; NOT_APPROVED / NOT_FROZEN, runtime_enabled=False`，**不得接线**。

两者混在同一个包名里，所以「谁准用、谁不准用」必须写死，否则下一个人（或下一轮 AI）
看到 `src/jarvis/approval.py` 有 18KB 实现，很容易直接 import 进来当授权来源——那会把
「草案记录」误当成「执行授权」。

## 二、活接缝清单（机器核验，见 `packaging/test_src_jarvis_boundary.py`）

`packaging/`（非测试文件）对 `jarvis.*` 的 import 目前只有这几处：

| 活接缝 | 谁在用 |
|---|---|
| `jarvis.k0.service` / `jarvis.k0.tasks.*`（contract/errors/journal/live/runner/self_dispatch） | `daemon_wiring`、`k0_tasks_runtime`、`inner_loop`、`k1_approval_bridge`、`upstream_watch` |
| `jarvis.mode` | `daemon_wiring` |
| `jarvis.k1_approval_outbox` | `k1_approval_bridge` |
| `jarvis.k1_self_review` | `k1_approval_outbox`（间接：规则分级 + 独立模型复核） |

`packaging` 通过 `daemon_wiring` 在启动时把 `src/` 注入 `sys.path`（`daemon_wiring:1836`），
所以这些接缝是真实可用的；除此之外的一切 `jarvis.*` 都**不许**出现在产品代码里。

## 三、冻结草案清单

除上表之外，`src/jarvis/` 下的顶层模块全部是草案，逐个在模块 docstring 里声明了状态标记
（`DRAFT` / `NOT_APPROVED` / `runtime_enabled=False`）。其中最容易误用的是：

| 模块 | 为什么不能当授权来源 |
|---|---|
| `approval.py`（K1-007） | 自述「Records are advisory, NOT execution grants」；ADR-013 的独立身份边界与一次性消耗**未实现**；`tool_policy.py` 的文档明确写了它**故意**不用这份草案的 MEDIUM 分级 |
| `autonomy_budget.py` / `autonomy_controls.py` | 额度与自主控制草案，未接线；`AutonomyQuota` 只被草案内部与 `k1_approval_outbox` 的延迟构造引用 |
| `repository.py` / `intent.py` / `worker.py` / `planner.py` / `cli.py` | K0 单机版执行器的完整一套，与现在的 `company_runner`/`task_workers` 是**两套世界观**；只在 `cli.py` 内部自洽，不进产品路径 |
| `release_approval.py` / `controlled_release.py` / `rollback.py` / `publisher.py` | 发布流水线草案（现在的发布走 `run/acceptance/**/deploy.py` + 部署锁） |

## 四、约束（守卫会失败的那种）

1. `packaging/` 的任何非测试文件**不得** import 活接缝清单之外的 `jarvis.*`。
   需要新接缝 → 先改本文件与测试里的白名单（是一次**显式**决定，不是顺手 import）。
2. `src/jarvis/` 下不在白名单里的顶层模块，docstring 开头必须有状态标记；
   新增草案必须自带标记（否则守卫失败）。
3. 草案若要转正，条件写在它的 docstring 里（例如 `approval.py` 要求先实现 ADR-013 的
   身份边界 + 一次性消耗），转正时同时：模块标记改为 `LIVE`、本文件与白名单各加一行、
   并补一条「产品路径确实在用」的测试。

## 五、为什么不删

这些草案里有一批**设计资产**（K0 任务状态机、ADR-013 的身份边界论述、发布/回滚设计），
删掉等于把论证过程也删了；而它们的价值恰恰在于「被读过、被否决过、被记录过」。
所以定位是**冻结 + 边界**，不是删除。真要清理时按模块逐个转正或归档，不在本项里做。
