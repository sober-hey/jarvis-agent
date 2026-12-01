# 服务器改动任务书：S3 网关补齐 9 个客户端入口所需路由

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
客户端（JARVIS-客户端 1.0.85）的活栈 `JarvisBackend` 目前只有 tasks 读、devices、mobile-approvals、capabilities、health、recordings、track、timeline、system-alerts。
**记忆、通知偏好、建任务、任务动作、播报回执**这 5 类入口在活栈里没有路由，只能被标成"当前版本不可用"（功能面积缩水）。
上游引擎 `packaging/web_server.py` **已经**有：`GET /api/memories`（返回 `{"memories":[...]}`）、`POST /api/tasks`、`GET /api/tasks/background`、`GET /api/tasks/t-<12hex>`、`POST /api/voice/playback`、`GET /api/health`。

## 要做（全部加在 `packaging/watch_gateway.py`，照抄文件里既有 local/upstream 路由的写法：`_compile(...)` + handler）
1. **记忆**
   - `GET /v1/memories` → 代理上游 `/api/memories`（原样透传 JSON，保留 `limit`/`q` 查询；
     上游若忽略查询串，网关按既有 `timeline` 的"本地裁剪"写法处理）。
   - `POST /v1/memories`、`PATCH|DELETE /v1/memories/{id}`：若上游不支持写，就用**网关本地 JSON 存储**（放在既有 data root 下、
     与 `system-alerts`/`devices` 同风格：原子写 tmp+replace、加文件锁），并写明"本地存储，未接引擎"。
     形状：`{"id","kind","text","created_at","updated_at","source"}`。
2. **任务**
   - `POST /v1/tasks` → 代理上游 `POST /api/tasks`（请求体原样转发，校验 body 上限，沿用 `LIMIT_*` 常量）。
   - `POST /v1/tasks/{task}/actions` → 若上游有动作端点就代理；没有则**只支持 `{"action":"cancel"}` 与 `{"action":"retry"}`**，
     且必须明确回 `501 not_implemented` + 中文说明（**不要假装成功**）。
3. **通知偏好**
   - `GET|PUT /v1/notifications/preferences`：网关本地 JSON 存储（同上风格），形状
     `{"enabled":bool,"quiet_hours":{"start":"HH:MM","end":"HH:MM"},"channels":{"bark":bool,"inapp":bool},"updated_at":ISO}`；
     `GET` 未设置时返回默认值（enabled=true, quiet 22:00-08:00, bark=true, inapp=true）。
   - `POST /v1/notifications/register`：保存设备推送 token（本地 JSON，去重，最多 10 条，返回 `{"ok":true,"count":N}`）。
4. **播报回执**
   - `POST /v1/voice/playback-receipts` → 代理上游 `/api/voice/playback`；上游 404 时回 `{"ok":true,"recorded":false}`（幂等、不报错）。
5. **健康补传下限**（与 S1 配套，S1 会提供 `health_upload.lower_collection_not_before(root, before=..., reason=..., actor=...)`）
   - `POST /v1/health/epoch-backfill`，body `{"before": ISO, "reason": "..."}`（body ≤ 4 KiB），
     调 S1 的函数、把它的返回原样回给客户端；S1 的函数还没落地时**先写 handler 并留 TODO 注释**，测试里用 monkeypatch 顶替。
6. **鉴权/限流**：全部走既有 Bearer 校验与 `LIMIT_*`；能力开关：新路由挂在 `capabilities.py` 既有机制下新增开关
   （`memories_v1` / `notifications_v1` / `tasks_write_v1` / `playback_receipts_v1`），默认 **on**，关闭时 404 `capability_disabled`（与既有风格一致）。
7. **测试**（写进 `packaging/test_watch_gateway.py`，照抄该文件的 fake upstream 写法）：
   每条路由：① 正常路径；② 未授权 401；③ 能力关闭 → 404 `capability_disabled`；④ body 超限 → 413；
   ⑤ 上游 5xx 的映射；⑥ 本地存储的原子性与并发（两次并发 PUT 后读回来是合法 JSON）。
