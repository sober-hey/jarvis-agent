# K0 正式执行交接

## 现状

K0 的任务层保持既有的队列、SQLite 账本、限时/输出预算、取消和
`sandbox.exec` bubblewrap 隔离。`JARVIS_K0_MODE=on` 只启动该任务层；是否
正式执行由数据根目录 `LIVE` 文件逐类决定。文件不存在、类别不在文件内，
或 `system.maintain` helper 不可执行时，任务仍为 shadow，产物仍在
`workspace/shadow/`。`device.*` 没有设备端实现，强制保持 shadow。

内循环仍由 `packaging/inner_runtime.py` 每轮最多 harvest 一个 K0 job；结果经
`SelfDispatch` 的游标回写 mind event，不改提示词，因此不增加提示预算。

## 修改文件

- `src/jarvis/k0/tasks/live.py`：LIVE、受保护路径、`/opt/jarvis`、归档校验门禁。
- `src/jarvis/k0/tasks/runner.py`、`spec.py`：逐类 active 路由、执行前失败关闭、
  账本审计和 best-effort `devmap beat k0`。
- `src/jarvis/k0/tasks/handlers/system_maintain.py`：固定 `sudo -n` helper JSON 接口。
- `src/jarvis/k0/tasks/handlers/workspace_write.py`：覆盖 `/var/lib/jarvis` 文件前归档并校验 SHA-256。
- `src/jarvis/k0/tasks/kinds.py`、`handlers/__init__.py`：注册 `system.maintain`。
- `tests/k0/test_k0_live_release.py`：live/shadow、护栏与 helper 桩覆盖。

## 提交列表

本地 `.git` 元数据在本次工作环境中不可写，尚未能创建分支或提交。恢复 Git
写权限后，应按以下顺序提交：

1. `test(k0): add live release guard coverage`（仅新测试）；
2. `feat(k0): gate formal task execution by LIVE allowlist`（实现）；
3. `docs(k0): add live execution handoff`（本文件）。

## 部署与收回

1. 合并经服务器 pytest 与密钥扫描验证的提交，重启 `jarvis-daemon`。
2. 确保 `/usr/local/etc/jarvis-k0/protected_roots.txt` 可读、每行一个绝对路径。
3. 在 `JARVIS_K0_ROOT` 下创建 `LIVE`，每行放一个类别，例如 `workspace.write`。
   可用 `JARVIS_K0_LIVE_FILE` 改位置；保护清单和归档根分别可用
   `JARVIS_K0_PROTECTED_ROOTS_FILE`、`JARVIS_K0_ARCHIVE_ROOT` 覆盖。
4. 一键收回：删除 LIVE 文件（或删去某一行），随后新任务立即回到 shadow；重启
   daemon 可同时清理进程内队列边界。

## 真实验收

- `workspace.write`：放行后提交一个新建文件任务，核查账本 `live.audit` 和 workspace 根产物。
- `sandbox.exec`：放行后运行无网络、只写 job 目录的命令，核查账本的 isolation receipt。
- `web.fetch`：仅在已有 allowlist/fetcher 可用时放行，核查产物与账本。
- `system.maintain`：确认 helper 可执行后，逐一以 `check`、`disk-report` 等白名单命令触发，核对 JSON 回注。
- `device.*`：不触发正式验收；仍为 shadow，待设备端单独授权与实现。

## 尚未完成/未验证

本机只有 Python 3.9，不能运行项目测试；本次未运行 pytest、服务器命令或重启。
`/var/lib/jarvis` 覆盖归档逻辑须在服务器临时数据根做实际验收。命令参数的显式
绝对路径会接受保护清单检查；shell 或解释器内部再构造的路径仍应由 bubblewrap
生产配置的 mount policy 做进一步隔离验证。
