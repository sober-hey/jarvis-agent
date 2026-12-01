# GOAL：JARVIS 全双工语音后端（MOSS-Live 首发）

**目标**：给 JARVIS 服务端加一层可插拔全双工语音。MOSS-Live 是第一个 provider；换别家只写一个 provider + 差异映射表，网关 / 账本 / 设备协议 / 大脑都不改。**只做服务端**，客户端由客户端 AI 做。

**开工先读**：
1. `docs/SYSTEM_DEVELOPMENT_HANDOFF.md` 顶部 3 条（当前真实状态）
2. `code/docs/research/duplex_voice_development_plan_20261114.md`（WBS 与验收）
3. `code/docs/research/duplex_voice_parallel_rules_20261114.md`（并行与撞车）

**范围**：只写 `code/voice/duplex/**`、本线测试与文档、`voice_port`（DELEGATED）、`voice_ledger`（`record_duplex_*`）、`voice_gateway`（P2 接线）、`voice_config`（`duplex` 键）、handoff 顶部条目、devmap 两个指定节点、`memory/state/JARVIS.md`。其它只读；范围外问题只在 handoff 记 `[note]`，不修。

**交接（硬规则）**：每步开工前读 handoff 顶部 3 条；做完在 handoff 顶部写 `[done]`（做了什么 / 证据路径 / 下一步）；上下文压缩前写 `[checkpoint]` 并更新 devmap 与 state。

**并行**：只做本线。撞车分 L1–L4：同文件不同区域合并、同接口停手对齐、同功能上报 Sir、共享文件只追加。要动白名单外文件或撞 L3 → 停，写 `[blocked]` 问 Sir。

**里程碑**：
- P0 影子：100 句 WAV 回放，出对比报告
- P0.5 已完成（17 测试绿）
- P1：mosslive provider + 委派桥 + 工具；真实会话跑通 10 个任务
- P2：网关接线 / 账本 / 多设备 / 降级 / 成本 / kill switch；现有 213 + 新增测试全绿
- 交付：客户端交接包 7 项

**完成定义**：代码与测试全绿 + P0/P1/P2 证据齐全 + 交接包交付 + handoff 顶部有 `[checkpoint]`；明确声明完成并列出未做项。

> 所有细节（产品决策 D1–D12、协议、AEC、客户端契约、验收标准）在开发方案与客户端契约里，本文件只做入口。
