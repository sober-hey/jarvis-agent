# 操作手册

遇到具体问题再翻，不用通读。

| 文档 | 什么时候看 |
|---|---|
| [RUN.md](RUN.md) | **第一次部署**，从零到能说话：依赖 → 引擎环境 → 配置 → 测试 → 起服务 → 接设备 → 排错 |
| [SKILLS.md](SKILLS.md) | **SKILL.md 技能管理**：导入/批准/主脑接线/工具用法/已知坑/真装命令 |
| [OPTIONAL_COMPONENTS.md](OPTIONAL_COMPONENTS.md) | **不随公开仓库分发的可选组件**（模型、音色等）：缺失时怎样、去哪下载、装到哪、怎么验收、许可限制 |
| [DEVICE_AGENTS.md](DEVICE_AGENTS.md) | **指挥设备上现成的 agent**（Codex/[CC]/Hermes）：接 MCP、登记设备、能力清单按需安装、审批与失败分类 |
| [LEARNING.md](LEARNING.md) | **边用边进化**：采什么/不采什么、三档开关、导出与评估、SetFit/Chronos 装法，以及"现在还没数据，多久再看" |
| [VOICE.md](VOICE.md) | 语音出问题（没反应 / 只有一句 / 声音小 / 别人说话它也答）：先取证的三条命令、故障对照表、参数出处 |
| [REVIEW.md](REVIEW.md) | 要发起一次评审、或想知道评审怎么取证 |

## 三条最常用的取证命令

```sh
tail -50 ~/.jarvis/voice-gateway.log          # 网关日志
tail -50 ~/.jarvis/daemon.log                 # 守护进程日志
launchctl list | grep jarvis                  # 两个服务是否在跑
```

生产环境（Linux）看 `journalctl -u jarvis-voice-gateway -u jarvis-daemon -n 100`。
