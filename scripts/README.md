# scripts/ — 运维与生成脚本

每个脚本都能单独跑；带副作用的都有干跑开关或只读模式。

| 脚本 | 用途 | 会不会改数据 |
|---|---|---|
| `run_quality_checks.sh` | 一键跑 ruff + pyright + pytest + 环境检查 | 否 |
| `run_regression.py` | 跑全量回归并落证据 | 只写证据目录 |
| `gen_code_map.py` | 从源码生成 `docs/CODE_MAP.md` | 只写这一份文档 |
| `healthcheck.py` | 探活：网关端口、日志新鲜度、守护进程心跳（含 degraded/failing_stages）、认知推进（mind.db 最近 model_response）、vendor 完整性、备份年龄、DB/WAL/磁盘/RSS 阈值；`--alert-state-dir` 去重 | 否（`--alert-state-dir` 只写去重状态） |
| `backup_data.py` | 数据根下全部 `*.db`（在线一致性快照 + `integrity_check`）+ `config.json`，sha256 清单，age 保留；`verify [--restore-into]` 核对/试恢复；密钥默认不备份（`--include-keys` 可选） | 只写备份目录 |
| `backup_mind_db.sh` | 旧路径的薄包装，转发到 `backup_data.py backup`（保留给现有 launchd/cron/systemd timer） | 只写备份目录 |
| `rotate_gateway_token.sh` | 轮换语音网关令牌：原子落盘、重启、校验监听；`--dry-run` 可先看 | 改令牌文件、重启网关 |
| `check_environment.py` | 校验运行环境（Python 版本、依赖、路径） | 否 |
| `evidence_status.py` | 汇总验收证据状态 | 否 |
| `export_mind_stats.py` | 导出记忆账本统计（行数、类别分布、增长） | 否 |
| `route_compliance_probe.py` | 探针：核对模型路由是否符合配置 | 否 |
| `install_piper_voice.sh` | 装英文 Piper 贾维斯音色：建独立 venv（`~/.jarvis/piper-venv`，不进主 `.venv`）、装 `piper-tts`、下模型（ModelScope 优先，失败转 HuggingFace）、自检合成一句话（自检逻辑内嵌在脚本里，不额外落 `.py` 文件；读 worker 响应有 60s 超时，卡住会清晰报错并非零退出，不会挂死安装）；`--sample <path>` 额外生成试听 MP3，`--skip-selftest` 跳过自检；幂等 | 只写 `~/.jarvis/piper-venv` 与 `~/.jarvis/models/piper/` |

## 约定

- 新增脚本要有 `--help`，破坏性操作要有 `--dry-run`。
- 不要在脚本里写死本机路径；用参数或环境变量。
- 脚本输出里不要打印密钥、令牌、手机号。
