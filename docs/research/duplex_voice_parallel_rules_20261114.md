# 并行施工与撞车处理规则（本会话专用）

日期：2026-11-14 ｜ 适用：全双工语音线（`voice-duplex-mosslive`） ｜ 目的：后台多条任务并行时，本会话只做自己的事，撞车不互相踩

---

## 1. 范围锁：只碰这些文件

**可写（白名单）**
- `code/voice/duplex/**`（本线新增目录）
- `code/voice/aec_eval.py`、`code/scripts/set_moss_key.py`、`code/scripts/设置MOSS密钥.command`
- `code/voice/tests/test_duplex_*.py`、`test_aec_eval.py`
- `code/voice/voice_port.py`（仅 `VoiceMode.DELEGATED`，已完成）
- `code/voice/voice_gateway.py`（仅 P2 接线，动之前先在 handoff 声明）
- `code/voice/voice_ledger.py`（仅新增 `record_duplex_*` 方法）
- `code/voice/voice_config.json`（仅新增 `duplex` 段）
- `code/docs/research/duplex_voice_*.md`、`code/docs/goals/duplex_voice_*.md`
- `docs/SYSTEM_DEVELOPMENT_HANDOFF.md`（**只在顶部追加**，不改他人条目）
- `data/devmap/features.json`（**只改** `voice-duplex-mosslive` 与 `voice-client-speaker-gate` 两个节点）
- `memory/state/JARVIS.md`（指针区）

**只读（禁止改）**
- 其它 `voice/*.py`（`voice_volcengine.py`、`voice_dashscope.py`、`voice_speaker.py`、`voice_live.py` 等）
- `packaging/**`、`src/**`、`apps/**`、`deploy/**`、`launchd/**`
- 其它 devmap 节点、其它线的交接段、其他人的分支/worktree

**看到问题不修**：范围外的 bug、重构、顺手优化，只在 handoff 写一条 `[note]`，不提交代码。

---

## 2. 施工隔离

1. 在独立 worktree 施工：`worktrees/duplex-voice-<timestamp>`，分支 `duplex/voice-<timestamp>`。
2. 生产目录 `work/mac-local` 与本会话只读；合入生产是单独的发布动作，不在本线内做。
3. 施工登记：`run/locks/duplex-voice.lock`（JSON：owner、pid、started_at、worktree、scope）。开工先抢锁，收工释放；锁存在且未过期（>12h）→ 先看 handoff，不硬抢。
4. 每个小步提交一次（本地 commit 即可），commit message 带 WBS 编号。

---

## 3. 撞车分级与处置

| 级别 | 场景 | 处置 |
|---|---|---|
| **L1 文件级** | 同一文件、不同区域被别人改过 | 先 `git diff` 看清；只合并自己的 hunk，保留对方；无法分离则按 L2 |
| **L2 接口级** | 同一函数签名、协议字段、配置键被别人改动 | **停手**。先在 handoff 写 `[blocked]`，列出对方改动与我的需求；对齐后再动 |
| **L3 语义级** | 同一功能出现两套实现（两个 provider、两个账本写法） | **停手**。上报 Sir 裁决，绝不并行两套 |
| **L4 共享状态** | handoff / devmap / config 被并发写 | 追加式：重读 → 只加自己的条目/节点 → 原子写；禁止整文件重写、禁止回滚他人 |

**判定撞车的四个信号**
1. 目标文件的 sha256 与我上次读取时不一致；
2. `git status` 出现不是我改的改动；
3. devmap 节点 `status=doing` 且 `task.owner` 不是我；
4. lock 文件存在且未过期。

---

## 4. 共享文件写入协议

### `docs/SYSTEM_DEVELOPMENT_HANDOFF.md`
- 只允许**在文件最顶部插入**新条目；不动任何既有段落。
- 写之前重读前 3 行；若顶部已变，插到新顶部之上，不覆盖。
- 条目带唯一标记 `<!-- duplex-voice-<wbs>-<timestamp> -->`，便于检索与冲突定位。

### `data/devmap/features.json`
- 写前重读 + 备份（`features.json.bak-<ts>-duplex`）。
- 只替换 `voice-duplex-mosslive` / `voice-client-speaker-gate` 两个节点对象，其它节点原样保留，保持 `indent=1`。
- 若文件 `updated_at` 晚于我上次写入 → 重读，重新应用“只改我的节点”的差异，再写。
- 绝不改别人的 `status/owner/order`。

### `voice_config.json`
- 只新增 `duplex` 键；若已存在，逐子键合并，冲突键按 L2 停手。
- 写前备份 `voice_config.json.bak-<ts>`。

---

## 5. 什么时候必须停下来找 Sir

1. 需要动白名单以外的文件；
2. 两个任务都声称拥有同一功能（L3）；
3. 撞车导致接口/协议要变（会连带客户端 AI 返工）；
4. lock 被别的会话持有且无法判断归属；
5. 发现别的任务正在改同一文件的关键区域，而我的改动必须覆盖它。

其余情况：按 L1/L2/L4 自行处置，处置结果写 handoff，不打扰 Sir。

---

## 6. 每步开工前自检（30 秒）

```
1) 读 handoff 顶部 3 条
2) 读 devmap 两个节点，确认 owner/status
3) 检查 run/locks/duplex-voice.lock
4) 对将要改的文件做 sha256，与上次记录比对
5) 不匹配 → 按撞车分级处理；全通过 → 开工
```

收工（或压缩前）：写 `[done]`/`[checkpoint]`，更新 devmap 两节点与 `memory/state/JARVIS.md`，释放 lock。
