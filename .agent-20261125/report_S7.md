# S7 报告（代写：工人跑完改动但被杀，未落报告）

## 结论
`/v1/memories` **整组路由已退役**（GET/POST/PATCH/DELETE 一律 404，且不碰上游）；`memories_v1` 能力键已删除；
网关 `GATEWAY_VERSION` → `0.1.4`；S3/S4/S6 留下的"网关本地记忆库"只保留一个一次性清理命令
`python3 packaging/watch_gateway.py retire-memories-store`（把遗留的 `watch-memories.json` 改名留档，**不导入引擎**）。

## 我（主脑）复核与收尾（工人没做完的部分）
1. `packaging/capabilities.py`：`memories_v1` 出现次数 = 0 ✅
2. `packaging/watch_gateway.py`：docstring/S7 注释、`_retired_memories_path()`、`retire_memories_store()` 均在；
   路由表里已无 `/v1/memories`；`/api/memories` 只出现在"禁止落到上游"的注释与黑名单里 ✅
3. **测试收尾（我改的）**：S6 留下的 7 条记忆用例与新语义冲突，已处理：
   - 删除 `test_42/test_43/test_53/test_54/test_55`（记忆读/改/删/405 语义）
   - `test_50`：路由分组从"下标切片"改成"按路由名筛选"（切片会随增删静默错位），并移除 4 条记忆路由
   - `test_52`：移除 2 条记忆限长条目 + 尾部两条记忆断言
   - 新增 `test_56_memory_routes_are_gone`：五种记忆请求全部 404，且 `upstream.requests == []`
4. **文档**：`GATEWAY_ROUTES_20261125.md` 已写明"记忆无路由、一律 404、为什么"；
   `CLIENT_REPLY_20261111.md` 我补了：样例里删掉 `memories_v1`、§1.4 表里标"已移除（2026-11-25 晚）"、末尾加变更记录。

## 验证（我亲自跑，原始输出）
```
packaging/test_watch_gateway.py + test_watch_capabilities.py + test_route_wiring.py
86 passed, 1 skipped, 10 subtests passed in 97.58s
```
（沙箱里 `pwd.getpwuid` 会 KeyError，用 `/tmp/testshim/sitecustomize.py` 兜底；产品代码未改。）

## 遗留
- 生产 data root 里若有 `watch-memories.json`，需要跑一次 `retire-memories-store`（我**没有**动生产数据目录）。
