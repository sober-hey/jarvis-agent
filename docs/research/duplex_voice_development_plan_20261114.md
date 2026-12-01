# 可插拔全双工语音（MOSS-Live 首发）开发方案

版本：v1.0 ｜ 日期：2026-11-14 ｜ 状态：执行中（P0.5 已完成）｜ 适用范围：**仅服务端**；客户端由客户端 AI 按交接包实施

---

## 0. 一页总览

**要做的事**：给 JARVIS 加一层可插拔的全双工语音后端。第一个驱动是 MOSS-Live；以后换任何一家全双工语音 API，只写一个 provider + 一张差异映射表，网关、账本、设备协议、大脑都不动。

**产品形态**：打开 JARVIS 客户端 → 自动弹出语音通话（像打电话）→ 可随时打断 → 挂断结束。语音对话全走全双工；文字输入与音频文件输入仍走现有级联链路（百炼 ASR → 大脑 → 火山 TTS）。

**不在本次范围**：客户端 Swift 改造（连续上行、AEC、端侧声纹门、通话 UI）、MOSS 音色克隆、视频与同传（P3 可选）。

**已完成**：`code/voice/duplex/` 抽象层 + fake provider + 契约测试（17 项全绿）；`voice_port.VoiceMode.DELEGATED`；离线 ERLE 工具；MOSS key 弹窗脚本。

**下一步**：P0 影子比对（纯服务端，用 WAV 回放，不需要客户端）。

---

## 1. 已定决策（不再重复讨论）

| # | 决策 | 出处 |
|---|---|---|
| D1 | 中英文**一副嗓子**，先用 MOSS 内置男声 | Sir 11-14 |
| D2 | **要真全双工**（通话中持续收音 + AEC） | Sir 11-14 |
| D3 | **声纹门在客户端做**（旁人音频不出设备） | Sir 11-14 |
| D4 | **客户端改造交给客户端 AI**；Hermes 只做服务端 | Sir 11-14 |
| D5 | MOSS key 用**弹窗**填写，存 `~/.jarvis/moss.key`（0600） | Sir 11-14 |
| D6 | 语音通话为主；**文字/音频文件走现有链路** | Sir 11-14 |
| D7 | 工具**全部可用，但走现有审批链**（按风险分级） | Sir 11-14 |
| D8 | 多设备默认**拒绝并提示**；`max_sessions` 可配（官方每用户每模型 1 会话，充值不改变） | Sir 11-14 + 官方文档核对 |
| D9 | 降级**不自动切**，提示 Sir 决定 | Sir 11-14 |
| D10 | 费用**计入 500 元/月额度**，账本从第一天记 | Sir 11-14 |
| D11 | 通话音频**不落盘**，只存字幕与账本 | Sir 11-14 |
| D12 | 无硬期限，按质量来 | Sir 11-14 |

---

## 2. 架构

```
JARVIS 客户端（客户端 AI 负责）
   │  ws：call_start / audio(16k PCM16, 连续) / playback_* / other_speaker / call_end
   ▼
voice_gateway（唯一持 key 的进程）
   ├─ ClientSession：通话状态机、generation、播放回执
   ├─ duplex/router：能力组合 → DELEGATED / NATIVE / BRAIN
   ├─ duplex/providers/mosslive：一条 MOSS WebSocket 的生命周期
   ├─ duplex/delegation：委派桥（去重、排队、回执、取消）
   ├─ duplex/tools：工具注册与审批挂钩
   └─ voice_ledger：voice_duplex_turn / playback / cost（origin=jarvis|foreground）
   │
   ├──► 大脑：chat_launcher / POST /api/timeline/chat（不变，同一把语音优先锁）
   └──► 降级：cascade（百炼 ASR → 大脑 → 火山 TTS），需 Sir 确认
```

**边界铁律**：上层只喂 / 只收 16 kHz 单声道 PCM16；重采样、编码、厂商协议全部关在 provider 内。

---

## 3. 能力模型（provider 契约）

`CapabilitySet` 七个位：`native_reply`、`verbatim_tts`、`delegation`、`tools`、`server_vad`、`video_in`、`interpreter`。

路由规则：
- `native_reply + delegation` → **DELEGATED**（MOSS 走这条）
- 只有 `native_reply` → **NATIVE**
- 只有 `verbatim_tts` → **BRAIN**
- 都没有 → 拒绝

归一化事件 12 类：`SpeechStarted/Stopped`、`UserTranscript`、`AssistantTranscript`、`AudioChunk`、`SpeechDone`、`BargeIn`、`TurnEnd`、`ToolCall`、`DelegationRequest`、`PlaybackAckNeeded`、`ProviderFailed`。

---

## 4. 工作分解（WBS，服务端）

### P0 影子比对（1–2 天）
**目的**：不接管发声，只用 WAV 回放量 MOSS 的判停/打断/转写，与现有 `UtteranceGate + 百炼` 对比。
- 输入：100 句固定语料（含 30 句英文、10 句数字/专名、10 句打断、10 句旁人干扰）。
- 做法：把 WAV 按实时速率喂给 MOSS 会话（`send_audio` 10ms 帧），记录 `input.transcript`、判停时间；同一段音频跑现有 ASR。
- 产出：对比表（判停误差、误切、转写字错率、首声延迟）、`run/acceptance/duplex-p0-<ts>/REPORT.md`。
- 验收：≥100 条样本，报告可复算，不消耗生产语音链路。
- 注意：P0 只用 `fake` 之外的**真实 MOSS provider 雏形**；不接客户端。

### P0.5 抽象层（done）
- `duplex/base.py` 能力位、事件、错误、PCM 校验
- `duplex/registry.py` 注册表；`router.py` 路由与降级链
- `duplex/contract.py` 契约测试；`providers/fake.py`
- 测试：`code/voice/tests/test_duplex_base.py`（17 项全绿）

### P1 真实 provider + 委派桥（5–7 天）
**P1.1 `duplex/providers/mosslive.py`**
- 连接：`wss://api.mosi.cn/v1/realtime?model=moss-live-1.0`（生产固定快照 `moss-live-1.0-2026-11-02`），Bearer 从 `~/.jarvis/moss.key` 读，0600 校验。
- `attach_session` + `delegation:{type:'client'}`；等 `session_attached`、校验 `data.delegation=="client"`。
- `session.update`：persona ≤8000、instructions ≤16000、tools ≤128；被拒 → `ConfigRejected`，不开麦。
- `change_voice`（voice_id）；`media.configure`（优先 24k 下行，退回 16k）；`client_context.update`（Asia/Shanghai）。
- 上行：10ms 帧、持续送静音；下行：PCM → 16k（或 24k）→ 事件 `AudioChunk`。
- 回执：`PlaybackAckNeeded` → 网关回 `playback.chunk.completed`；`playback.stopped(played_audio_ms)`。
- 错误：抓全官方错误码，映射 `retry / reconnect / degrade / drop` 四类；未知码按 degrade。
- 重连：同 `session_id` + 同 user + **逐字重放创建选项**；失败则新建并记 `context_lost`。

**P1.2 `duplex/delegation.py`**（MOSS 委派桥，Python 移植官方 TS SDK 语义）
- 去重：`delegationId + JSON(任务签名)`；同 ID 不同签名 = 冲突；同 ID 同签名 = 忽略。
- 串行写链；进度 ≤600 UTF-8 字节；结果 ≤2000 Unicode 字符（超长摘要）。
- 回执 15 秒；被拒/超时 = 整桥致命停止、不重发。
- 取消宽限 5 秒；超时记 `CANCELLATION_UNCONFIRMED` 并丢结果。
- 并发 1、排队 8、执行时限 600 秒；`purpose=reasoning` 走 `thinking.append`（静默），`task` 走 `commentary.append`（播报）。
- 失败文案中文（默认英文会被念给 Sir）。

**P1.3 `duplex/tools.py`**
- 工具注册表：名称、JSON Schema、同步/异步（`sync` / `async_query` / `async_effect`）、风险等级。
- 快车道：sync ≤2 秒预算、并发 2；慢车道：委派并发 1。
- 审批：风险等级 ≥ 写操作 → 调现有审批链（K1/K3）；审批中给 MOSS `in_progress` 进度；超时作废并中文告知。
- 幂等：`turn_id + intent` 作为幂等键，防模型“工具 + 委派”重复执行。

### P2 网关接线、账本、降级、成本、观测（4–6 天）
- `voice_gateway`：`--voice-backend duplex|cascade`、`call_start/call_end`、`duplex_state` 推送、音频双向路由、generation ↔ run_id 映射、播放回执转发。
- 多设备：`max_sessions`（默认 1），第二台拒绝并提示；owner 切换时保持同一 MOSS 会话、只换音频源。
- 降级：`degraded_pending` → 客户端两个按钮（切/结束），10 秒无选择结束；切后走 cascade。
- 账本：`voice_duplex_turn`（run_id/turn_id/user_text/assistant_text/first_audio_ms/interrupted/played_ms/origin）、`voice_duplex_session`（时长、provider、断开原因）、成本字段（秒/估算金额）。
- 记忆隔离：`origin=foreground` 的文本不进记忆/知识图谱。
- 配置：`voice_config.json` 增 `duplex.{active,fallback,providers,max_sessions,cost}`；旧配置无 `duplex` 段按 cascade。
- 状态：`gateway-status.json` 增 `duplex_active`、`duplex_capabilities`、`duplex_degraded`、`moss_session_age`、`moss_delegations_left`。
- kill switch：`JARVIS_VOICE_BACKEND=cascade` 即时回退，不重启。
- 观测：三段延迟（设备帧时间/网关转发/provider 首块）、打断延迟、委派成功率、ack 失败、重连与上下文丢失次数。

### P3 可选（3–5 天）
- 视频/屏幕共享（`media.mode` tagged-v1、JPEG 512/0.75/1fps）
- 同声传译（`/v1/realtime/interpret`）
- 第三个 provider 验证抽象（只写差异映射，不改上层）

---

## 5. 客户端交接包（服务端做完后交付，不由 Hermes 实施）

1. `duplex_voice_client_contract_20261114.md`（现有）+ 本方案第 2 节。
2. 协议完整字段表（含 `call_start/call_end/duplex_state/playback_*`）。
3. AEC 要求与四个坑（Apple Voice Processing、预热、格式、路由）。
4. 端侧声纹门要求（CAM++/CoreML、Keychain、只存 embedding）。
5. **假网关**：用 `fake` provider 起一个本地网关，客户端无需 MOSS key 即可联调。
6. 测试向量：far/mic/processed 三段 WAV + `aec_eval.py` 用法。
7. 验收清单（ERLE ≥15 dB、自打断 0/100、回执误差 ≤150 ms、声纹误判率、老客户端兼容）。

---

## 6. 交接纪律（硬规则，违反即停）

### 6.1 三个必读时点
1. **每个小步骤开工前**：读 `docs/SYSTEM_DEVELOPMENT_HANDOFF.md` **最上面 3 条** + 本方案当前阶段 + 开发地图节点 `voice-duplex-mosslive`。没读不许改代码。
2. **每个小步骤做完后**：在 `docs/SYSTEM_DEVELOPMENT_HANDOFF.md` **顶部**追加一条 `[done]`，写清做了什么、证据路径、下一步。
3. **上下文压缩前 / 会话结束前**：追加一条 `[checkpoint]`，包含：当前 WBS 编号、已完成、未完成、在途任务、下一步、已知风险；并更新 `data/devmap/features.json` 的 `voice-duplex-mosslive` 节点与 `memory/state/JARVIS.md` 指针。

### 6.2 交接条目模板（贴到 handoff 文件顶部）
```
## ★ <ISO8601> <WBS 编号> <步骤名> [start|done|blocked|checkpoint]
<!-- duplex-voice-<wbs>-<timestamp> -->

读了：docs/SYSTEM_DEVELOPMENT_HANDOFF.md 顶部 N 条；本方案 §X；devmap 节点。
做了什么：<一段话，含关键决定>
证据：<测试命令/日志/报告/文件绝对路径>
下一步：<WBS 编号 + 一句话>
风险/待决：<没有写“无”>
```

### 6.3 步骤粒度
- 每个 WBS 子项 ≤ 2 人日；跨天的任务必须拆成可验收的小步。
- 每步必须有“可复算的证据”（测试通过数、报告路径、日志行），不接受“应该没问题”。

### 6.4 真相源优先级
1. `docs/SYSTEM_DEVELOPMENT_HANDOFF.md`（最新状态，顶部为准）
2. 本方案（范围与顺序）
3. `data/devmap/features.json`（节点状态）
4. `memory/state/JARVIS.md`（只放指针）

冲突时以 handoff 顶部为准，并在 24 小时内回写本方案（版本号 +1）。

---


### 6.5 并行施工（本会话只做自己的）
后台有多条任务并行：本线只写 §4 列出的文件，其它只读；见 `duplex_voice_parallel_rules_20261114.md`。撞车按 L1–L4 分级：同文件不同区域合并、同接口停手对齐、同功能上报 Sir、共享文件只追加。施工在独立 worktree/分支，`run/locks/duplex-voice.lock` 登记归属。

## 7. 完成定义（DoD）

**P1 DoD**：真实 MOSS 会话能跑通 10 个任务（查资料/读文件/控制设备各 ≥3），被打断可恢复；委派桥契约测试全绿；账本三元组零缺口；逐字相似度报表产出。
**P2 DoD**：多设备拒绝语义正确；降级手动确认可用；成本字段与 500 元额度打通；`gateway-status.json` 字段齐全；kill switch 演练成功；现有 213 个 voice 测试全绿 + 新增测试全绿。
**交付 DoD**：客户端交接包 7 项齐全；`memory/state/JARVIS.md` 指向本方案与 handoff；一条 `[checkpoint]` 交接条目在顶部。

---

## 8. 风险与未决

| 风险 | 处置 |
|---|---|
| MOSS Beta/限免/并发 1 | 保留 cascade；`max_sessions` 可配；企业配额另行确认 |
| 曲解“充值解并发” | 官方文档为准，代码不假设多会话 |
| 逐字保真 <0.9 | 单独登记；必要时单句切火山（需评估双声源） |
| 24k 下行设备不支持 | 退回 16k，音质验收记录 |
| 会话 32 条委派上限 | 闲置轮换；余量 <5 提前换 |
| 委派任务改动副作用 | 全部走审批链；P1 先开文件读写与设备控制，花钱类后置 |

**未决**：企业配额能否提并发；MOSS 是否有会话最长时长限制（联调实测）。
