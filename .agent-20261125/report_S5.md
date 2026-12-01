# S5 中止报告（记忆并库：引擎加 create 端点 + 网关改代理）

**结论：S5 未按任务书执行完成 —— 它在执行途中被任务书 S6 明确作废，我已停下并回退。**
没有 commit / reset / checkout；`packaging/watch_gateway.py` **一个字节都没有被我改过**；
`packaging/web_server.py` 的引擎侧改动已完整回滚到 S5 动手之前的状态。

## 1. 为什么停：S5 被 S6 作废，且语义相反

| | brief_S5.md（17:59） | brief_S6.md（18:07，后出现） |
|---|---|---|
| 产品语义 | App 可以**新建**记忆，且必须落进引擎 facts | "记忆也是 JARVIS 进行总结，你 app 总结个什么又新建个什么？"——App **不新建** |
| `POST /v1/memories` | → 上游 `POST /api/memories` | → 一律 `405 memory_create_not_allowed` |
| `POST /api/memories`（引擎） | **要新增**这个端点 | "上一条任务书 S5 已作废并已终止，不要按它做；`web_server.py` 本轮**一个字都不许改**" |
| 本地 `watch-memories.json` | 一次性迁移进 facts | **不要**迁移进 facts，改名 `.retired-<时间戳>` |

同时现场还有另一个活体 worker 在改同一个文件：

- `.agent-20261125/pids_S6C2.json` = `{"S6": 90809, "C2": 90810}`（S5 的 pid 85994 已不在跑）；
- 我在 18:08 读 `watch_gateway.py` 时它还是 S3/S4 口径；18:12 我再去看，文件已被外部改写，
  文件头 docstring 已经是 S6 口径（"S6 retired the third document, watch-memories.json…
  POST /v1/memories answers 405 memory_create_not_allowed…"），mtime 18:12。

结论：继续按 S5 写 `watch_gateway.py`，等于**覆盖另一个正在跑的 agent 的成果**，并且会交付
一个用户刚刚明确否定的产品行为（App 造记忆）。所以我停手，把已做的引擎侧改动完整撤回。

## 2. 我做了什么，又怎么撤回的

改动只落在 `packaging/web_server.py`（6 个 hunk，全部是我加的），逐条如下（回退前行号）：

| 位置（回退前） | 改动 |
|---|---|
| `web_server.py:137-147` | 新增常量 `MEMORY_CREATE_BODY_LIMIT=8192`、`MEMORY_CREATE_MAX_CHARS=4000`、`MEMORY_FACT_MAX_CHARS=1000`、`MEMORY_CREATE_SESSIONS` |
| `web_server.py:1083-1086` | `do_POST` 路由把裸 `/api/memories` 也交给 `memory_post()` |
| `web_server.py:1666-1742` | `memory_post()` 增加新建分支（同一把 `launcher-session.lock`，忙则 409 `conversation_busy` + 中文 detail；content 1..4000 校验；非 JSON 415 / 超 8 KiB 413） |
| `web_server.py:1749-1830` | 新增 `memory_create()`（201 created:true / 200 created:false / 200 tombstoned:true 三种如实回报）与 `memory_index_fact()`（复用 `memory_bus.remember` → `MemoryIndex.sync` → `apply_product_facts`，不新起线程） |

撤回方式（不用 git）：

```
cp .agent-20261125/before/packaging__web_server.py packaging/web_server.py
diff -q …     → 空（RESTORED_CLEAN）
grep -c 'MEMORY_CREATE\|memory_index_fact\|memory_create(' packaging/web_server.py → 0
```

回退前我已核对：`diff before/packaging__web_server.py packaging/web_server.py` 只有 6 个 hunk，
且 6 个全部是我的改动（逐 hunk 看过），所以拿这份快照覆盖 = 精确回到 S5 动手前的文件，
没有顺带丢掉别人的改动。

## 3. 停放的工作（要恢复 S5 时可以直接用，但现在**不在**工作树里生效）

```
.agent-20261125/parked_S5/web_server_S5_engine_create_endpoint.patch   # 9566 字节，可 patch -p0 打回
.agent-20261125/parked_S5/test_memory_create_api.py                   # 端点级 HTTP 用例（已移出 packaging/）
.agent-20261125/parked_S5/web_server.py.with-S5-edits                  # 改完的整份文件，备查
```

`test_memory_create_api.py` 覆盖了 S5 §A2 要求的全部用例（新建落 facts + `GET /api/memories` 可见、
重复 created:false 且不增行、删除后同内容 → tombstoned:true、body 超限 413、非 JSON 415、
锁被占 409、以及索引投影后 `MemoryIndex.search` 能召回）。

**未验证（诚实说明）：** 这套用例我一次都没跑绿过。本机现在连既有的
`packaging/test_web_tasks.py` 都失败在同一个地方——
`jarvis_web_launcher.LauncherError: 自有配置无效；须为专用 0600 配置及 0700 父目录…`
（`test_web_tasks.py: 1 failed, 1 passed`，日志 `.agent-20261125/logs/S5_probe_web_tasks.log`），
说明是环境里 config 校验漂移，不是用例写法的问题；但结论仍然是：新端点**没有**跑通测试。

## 4. 遗留

1. **`POST /api/memories` 不存在**（照 S6 的要求），App 侧写记忆的能力按用户口径取消；
   若将来要恢复，`parked_S5` 里的 patch 需要重新过一遍 S6 之后的 `web_server.py`。
2. `product_memory.MemoryStore.bounded()` 的硬上限是 **1000 字**，而 S5 任务书写的是 1..4000：
   两者不一致，恢复 S5 时必须二选一（我当时的处理是 1000 以上如实 400，不截断）。
3. 记忆写入路径上的 `launcher-session.lock` 保护、`memory_index` 投影链路这次没有落地，
   S6 只做读/纠错/删除，所以这部分缺口仍在 —— 但按 S6 的产品语义，它**不需要**存在。
4. 本轮我没有写 `report_S6.md`、没有碰 `docs/contracts/*`（那是 S6 worker 的活）。

## 5. 需要用户确认

- 记忆到底谁产生：**只有 JARVIS 从对话总结**（S6 口径，我已按此停下），还是**App 也能新建**（S5 口径）？
- 如果确认走 S6，本报告即为 S5 的终态；如果要捡回 S5 的引擎端点，
  我可以把 `parked_S5` 的 patch 过一遍 S6 之后的代码再落地（需要允许改 `web_server.py`）。
