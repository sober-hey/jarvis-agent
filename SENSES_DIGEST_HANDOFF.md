# Senses digest 交接

## 链路变化

改前：`LocationAdapter`、`HealthAdapter`、ActivityWatch 等逐条 `SenseEvent` 写进 daemon inbox，随后以 `senses:<source>` 写入 `mind.db`；超过阈值后 `compact_pending` 仅按来源/五分钟窗口计数。

改后：默认适配器直接从原始审计存储生成语义事件。`digest:location` 为 `place_stay` / `trip`，`digest:health` 为 `health_hourly` / `health_daily` / `health_anomaly`，`digest:mac` 为每小时一个已脱敏 Mac 摘要。daemon 仍将所有收到事件标记 delivered，但只将 `digest:*` 写入 mind。`JARVIS_SENSES_RAW_TO_MIND=1` 是临时回退开关；`JARVIS_SENSES_RAW_ACTIVITYWATCH=1` 才启用旧 ActivityWatch 原始适配器。

原始定位 JSONL、health SQLite、ActivityWatch SQLite 均不改动，继续作为审计源。

## 文件与参数

- `packaging/senses/digest.py`：纯标准库 haversine、Li 滑窗停留识别、100m 连通地点、健康聚合/异常、Mac 文件校验。
- `packaging/senses/api.py`：默认改接摘要适配器。
- `packaging/daemon_wiring.py`：摘要白名单和原始数据回退开关。
- `packaging/curiosity.py`：识别 `digest:*`，并映射到既有来源能力。
- `scripts/senses_digest_backfill.py`：默认 dry-run，`--apply` 才写入 mind。

定位参数：100m、最短 5 分钟、相邻点间断超过 15 分钟切断；坐标只保留三位小数；地点 ID 为确定性 `place-` 哈希，夜间 22:00–07:00 累计停留最长者标为家。出行方式为速度粗分（<2.5m/s 步行、<7m/s 骑行、其余乘车）。健康异常为个人近 14 天均值 ±2.5 标准差，另含静息心率 >100 / <40 硬阈值。

## 部署

1. 部署代码后保持 `JARVIS_SENSES_RAW_TO_MIND` 未设置或为 `0`。
2. 将 Mac 端产物放到 `/var/lib/jarvis/senses/digests/mac/mac-YYYYMMDDHH.json`；设置 `JARVIS_SENSES_ROOT=/var/lib/jarvis/senses`（目录结构应含 `tracks/`、`health/health.db`、`digests/mac/`）。
3. 先运行 `python3 scripts/senses_digest_backfill.py --root /var/lib/jarvis --since 2026-10-14` 检查数量，再在批准后加 `--apply`。
4. 如需短暂回退原始入库，显式设 `JARVIS_SENSES_RAW_TO_MIND=1`；恢复后移除该变量。

## 日摘要与地点注册表（2026-10-28 增补）

`digest:day` 现在由 `DayDigestAdapter` 在三个来源摘要之后生成，而不是由定位适配器单独生成。它从原始定位、健康库和已脱敏 Mac 小时文件重新汇合当日事实：地点时间线、健康异常与汇总、出行、Mac 活跃/离开时长和前三个类别（无窗口标题、URL 或录音原文）。文本按 UTF-8 **字节**限制在 1500 以内；超长时严格按地点时间线 → 健康异常/汇总 → 出行 → 电脑使用的顺序保留，低优先级部分先被截断。

地点注册表为 `JARVIS_SENSES_ROOT/digest_places.sqlite3`（补算时为 `--root/senses/digest_places.sqlite3`）。每个新停留点的聚类质心若在既有地点 100m 内，就复用其 `place_id`；否则登记新的确定性 ID。实时 `LocationDigestAdapter`、`DayDigestAdapter` 与 `senses_digest_backfill.py` 都使用这一文件。它只保存地点 ID 和坐标质心，不保存原始轨迹；部署用户应让服务帐户对该文件和其目录拥有写权限，并把它视为可从原始审计源重建的派生状态。

新增/更新的测试覆盖跨日 100m 内 ID 复用，以及日摘要的四类内容、UTF-8 1500 字节限制和优先级截断。服务器仍需用生产 Python 3.11 运行完整测试并对真实只读副本回放。

## 容量预期与未完成项

以单日约 8.2 万条定位点为例，若有少量停留/出行，预计进入 mind 的定位摘要为个位至十余条；健康最多约 24 个小时摘要加 1 个日摘要及少量异常，Mac 最多 24 个小时摘要，再加 1 个日摘要。即典型日约 30–70 条，而非 8 万条；这是基于上限和通常通勤形态的估算，尚未在生产源上实测。

尚未完成：地点人工命名/合并/拆分工作流尚未实现；当前 100m 注册表只解决跨天稳定 ID，不是长期漂移校正或人工语义地点管理。本机只有 Python 3.9，且项目现有模块要求 Python 3.11，所以本交接不把本机测试视为通过。服务器验收应运行新增测试、回放真实只读副本、检查 `digest_places.sqlite3` 的跨日复用，以及核查 `mind.db` 不再新增 `senses:overland`。
