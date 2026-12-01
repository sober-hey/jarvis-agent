# 服务器改动任务书：S1 健康补传下限可下调（collection_not_before）

仓库：`/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（git 分支 feature/k3.1-control-plane，**工作树已有 187 个未提交改动，属于另一条线，别碰、别 commit、别 reset、别 checkout**）。
改前快照已存在 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/before/`（我做的），你只允许改任务书点名的文件。
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`（3.12，pytest 9.1）。测试命令：
```bash
cd /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local
/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python -m pytest <你的测试文件> -q --no-header -p no:cacheprovider > /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/logs/<name>.log 2>&1 &
```
（**必须后台跑**：这些测试文件单个要跑几分钟，前台会超时。跑完读 log 末尾。）

## 铁律
1. 只改点名文件；不改引擎 `web_server.py`（除非点名）；不 commit；不动 `data*/`、`etc/`、`bin/`。
2. 新增对外行为必须：① 有测试（新测试写在点名的测试文件里，风格照抄同文件既有用例）；② 只在能力开关/鉴权下暴露；③ 错误用**中文人话**（这个项目的既有风格）；④ 向后兼容（老客户端不受影响）。
3. 不要放宽既有校验来"跑通"；不要吞异常。
4. 结束时报告：改了哪些文件（行号）、新增/修改的对外契约、测试原始输出末 20 行、遗留风险。

## 背景
`packages/health_upload.py:473-543`：`_record(...)` 里 `if start < collection_not_before: return None, "before_collection_epoch"`。
也就是说**早于「首次建库时刻」的健康记录一律被整条拒**，用户换手机/重装后想补更早历史永远补不进来（生产 `sleep` 表 0 行、历史缺失的真因之一）。
`upload_owner_state` 表已有 `epoch` / `collection_not_before` 两列（`:1096`、`:1261`、`:1702`）。

## 要做
1. 新公开函数（模块级，带 docstring，署名 `S1 / 2026-11-25`）：
   `lower_collection_not_before(root, *, before: str, reason: str, actor: str) -> dict`
   - `before` 是 ISO8601（必须是过去时间；未来时间拒）；只允许**下调**（新值 ≥ 旧值时不改，返回 `changed: false`）；
   - 原子更新（同一事务/同一把锁，沿用该模块既有写法），并把 **epoch 加 1**（因为下限变了，`data_epoch` 要变，让客户端重新对账）；
   - 审计：往该模块既有审计/日志路径写一条 `{at, actor, reason, before, old, new}`（若模块没有审计表，就在同一 DB 里建 `owner_state_audit` 表并写；**不要写 data/ 之外的路径**）；
   - 返回 `{"changed": bool, "collection_not_before": <new ISO>, "data_epoch": <int>}`。
2. `status` 输出（`:1261` 附近那条 SELECT 的产出）里补 `"collection_floor_adjustable": true` 与 `"backfill_hint"`（一句话中文），让客户端知道能补。
3. 测试（写进 `packages/test_health_upload.py`，或新建 `packages/test_health_backfill.py` 并在报告里说明）：
   - 下调后，一条 `start` 早于旧下限、晚于新下限的记录**能入库**（对照：下调前同一条被 `before_collection_epoch` 拒）；
   - 只降不升：传更晚的时间 → `changed: false` 且值不变；
   - 传未来时间 → 被拒（明确错误码）；
   - 并发调用两次 → 值单调不增、`data_epoch` 只加不多算；
   - 审计表里有对应行。
