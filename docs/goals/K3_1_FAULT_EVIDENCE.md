# K3.1 故障注入证据（2026-11-14）

- 脚本：`scripts/spine_sim.py`
- 命令：

```bash
PYTHONPATH=src:packaging .venv/bin/python scripts/spine_sim.py --steps 20000 --crashes 200
```

- 结果：

```json
{
  "steps": {
    "events": 20000,
    "duplicates": 10000,
    "restarts": 20,
    "facts": 30001,
    "seq": 30001,
    "integrity": true,
    "seconds": 46.68
  },
  "crashes": {
    "crashes": 200,
    "facts": 601,
    "seq": 601,
    "integrity": true
  }
}
```

说明：crash 用子进程 `os._exit(0)` 模拟未 `close()` 的进程死亡，父进程逐个 `waitpid` 后重开 SQLite 校验；`facts == seq` 且 `integrity=true` 表示已提交事实没有丢失、fact 序列连续。该测试不是断电恢复证明，生产部署仍需保留回滚点。
