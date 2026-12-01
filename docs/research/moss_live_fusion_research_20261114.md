# MOSS-Live 全双工语音 × JARVIS 融合研究

日期：2026-11-14 ｜ 性质：调研 + 融合方案（待 Sir 批）｜ 结论一句话：**MOSS-Live 正好把"前台"（听/说/判停/打断）和"后台"（推理/工具/长任务）分开，而它把后台留给"客户自己的 Harness"——所以融合点不是"换大脑"，而是"让 MOSS-Live 当前台嗓子，JARVIS 当它指定的后台"。**

---

## 一、先分清两件事（避免与 11-05 的决定冲突）

| | 11-05 删掉的那个 MOSS | 本方案的 MOSS-Live |
|---|---|---|
| 形态 | 开源权重，本机跑（1.7B / 0.1B） | 云端 API（`wss://api.mosi.cn/v1/realtime`） |
| Sir 的评价 | "都不行，太卡了，都删了，以后换机子再说" | 尚未评估 |
| 是否占本机算力 | 占，且卡 | 不占，本机只做采集/播放/门控 |

结论：**不违反"语音全云端"**。MOSS-Live 本身就是云服务，和火山 TTS、百炼 ASR 同级。

---

## 二、MOSS-Live 是什么（已核实的能力与硬指标）

来源：<https://www.moss.cn/models/moss-live>、<https://platform.moss.cn/docs/scenarios/moss-live>、<https://platform.moss.cn/docs/reference/moss-live>、npm 包 `@mossai/mosslive@0.1.0` 源码。

**能力**：边听边说／真打断（区分"思考停顿、嗯嗯附和"与"抢话"）／选择性注意（分清对谁说话、旁桌聊天）／跨轮连续性（改口、回到被打断的话）／实时视频理解（摄像头或屏幕 JPEG 流）／**工具与长任务不打断对话**（前后台双模型 + 协调层）／同声传译。

**协议要点**
- 一条 WebSocket：`wss://api.mosi.cn/v1/realtime?model=moss-live-1.0`，`Authorization: Bearer <key>` 只在握手头（浏览器不能直连，必须服务端代理）。
- 上行音频 16 kHz 单声道 PCM S16LE、按实时速率推、**说完继续推静音**（模型靠静音判停）；下行音频 **48 kHz** 单声道 PCM S16LE、裸二进制无前缀。开 `media.mode=tagged-v1` 后上行加类型字节：`0x00` 音频 / `0x01` 摄像头 / `0x02` 屏幕。
- 播放要回执：每块播完发 `playback.chunk.completed`（带 `run_id/turn_id/chunk_id`），整段播完发 `playback.completed`；被打断发 `playback.stopped` + `played_audio_ms`。**不回执模型就不知道播到哪，打断与"接着说"都靠它。**
- 人设：`session.update.persona{name, aliases, prompt≤8000 字}` + `instructions`（业务规则，累计 ≤16000 字；只传 instructions 保留原人设）。
- 音色：`change_voice{voice_name: <voice_id>}` → `voice_changed`。voice_id 来自 `GET /v1/audio/voices`，也可用 `POST /v1/audio/voices`（multipart 上传参考音频）**克隆**出可复用 voice_id。
- 时区/位置：`client_context.update`（不传按北京时间）。

**两个"挂 JARVIS"的地方（这是全部关键）**
1. **自定义工具**（`session.update.tools`，≤128 个）：同步工具模型等你结果（≤约 2 秒的用它）；`execution_mode: async_query`（只读查询，必须 `read_only:true`）/ `async_effect`（有副作用，必须 `read_only:false`）声明为异步：模型先说一句"我查一下"，这一轮结束，用户可继续说话，结果回来后 `conversation.item.create`（同 `call_id`）+ `response.create` 再开口。限制：每会话 128 个异步任务、每任务 32 版、同时 4 个、单次 ≤120 秒。
2. **后台 Client 委派**（`attach_session` 带 `delegation:{type:'client'}`）：MOSS 把"复杂推理/长任务"整件交给你自己的 Harness。这就是官方的"后台模型"接口，也就是 JARVIS 的大脑接口。

**委派协议（我从 SDK 源码逐帧核过，可直接用 Python 重写）**

| 方向 | 帧 | 关键字段 |
|---|---|---|
| ← | `session_attached` | `data.session_id`、`data.delegation` 必须 `= "client"` |
| ← | `session.delegation.created` | `data.delegation.id`(≤256)、`data.delegation.target`、`data.objective`(≤2000 字)、`data.purpose`(`task`\|`reasoning`)、`data.context`(≤6 条 × ≤600 字) |
| → | `session.thinking.append` | `{event_id, delegation_id, content(1..2000), status}`（静默回传事实/进度，不播报） |
| → | `session.commentary.append` | 同上，但**可播报**：`in_progress` 报告进度；`completed`/`failed` 交最终结果 |
| ← | `session.thinking.appended` / `session.commentary.appended` | `data.client_event_id` 确认；`error.data.error.client_event_id` 表示被拒 |
| ← | `session.delegation.cancelled` | `data.delegation_id`：必须停执行、丢后续结果 |

SDK 的默认语义（必须照抄，否则会静默丢结果）：并发 1、排队 8、执行时限 10 分钟、**回执 15 秒**、取消宽限 5 秒、单条进度 ≤600 UTF-8 字节、最终结果 ≤2000 字、按 `delegationId + 任务签名` 去重、**回执丢失/被拒即整桥致命停止且不自动重发**。另有 `session.commentary.append` 的 `timeout_ms`（"当前回复等待结果多久"）文档提到、SDK 未用，联调时实测确认。

**限制与计费（决定它能不能当主链路）**
- **并发 1 个会话 / 每个用户 / 这个模型**；平台容量满时即使你没会话也可能开不起来。
- **Beta，限时免费**（0 积分），商业化政策未定。
- 委派记录每会话 ≤32 条；单条回传 ≤2000 字（长结果要先摘要）。

---

## 三、JARVIS 现状（要融合的那一半）

- **链路是半双工级联**：设备端 VAD/`UtteranceGate` → 上行 PCM → `voice_gateway.ClientSession.commit()` → 声纹（CAM++，阈值 0.35）→ 百炼 `qwen3-asr-flash`（12 秒上限、重试 1 次）→ 语气词过滤 → 大脑（`LauncherBrain`→`chat_launcher`，或 `POST /api/timeline/chat {prompt, attempt_id, source_channel:"voice"} → {text}`）→ 火山 `seed-tts-2.0` 双向流式 MP3 → 设备播回 `playback_done` → `voice_ledger` 落账。打断/换设备靠 `generation` 编号隔离。
- **接缝已经留好**：`voice/voice_port.py` 里 `DuplexVoiceBackend` / `VoiceEventSink` / `VoiceMode.BRAIN|NATIVE` / `SpeakPriority` 就是为"将来插一台全双工后端"写的；`voice_live.self_evaluate()` 自己写的改进方向第一条是"在既有 voice port 上注入一台全双工语音后端，而不是把级联当双工"。
- **保底机制已有范式**：`FailoverSpeech`（火山主/百炼备、sticky 游标、300 秒冷却、半开重试、首包截止）。
- **已有硬规矩**：语音优先的模型锁、`entries` 唯一事实表、凭据隔离（`.key` 0600，设备不持 key）、网关不上公网。

**结论：JARVIS 缺的正是"判停/打断/选择性注意/低延迟发声"这一层；MOSS-Live 缺的正是"真实能力与人格"。两块拼图互补。**

---

## 四、四种融合形态（对比后只推荐两种）

| 方案 | 做法 | 延迟 | 音色 | 人格/逐字可控 | 结论 |
|---|---|---|---|---|---|
| **A 前台接管 + 后台委派**（推荐） | MOSS-Live 当耳朵+嘴+轮次；`delegation:client` 把事交给 JARVIS 大脑；JARVIS 结果用 `commentary.append` 让它播报 | 最低（首声 <1 s 可达） | 只能是 MOSS 音色/克隆音色 | 会被模型"复述"，需强约束 | **主目标** |
| **B 只加工具（tools）不走委派** | 用自定义工具把 JARVIS 能力暴露给 MOSS | 低 | 同上 | 更不可控（MOSS 自己组织话） | A 的子集，作为 A 的补充（快操作走 sync 工具） |
| **C 旁路影子**（推荐做第一步） | MOSS 只接一条"只听不接管"的会话，输出仍走火山链路；用它比对判停/打断/拒识 | 不改现状 | 不变 | 完全不变 | **P0 落地第一步，零风险** |
| **D 独立功能件** | 同声传译 `/v1/realtime/interpret`、实时视频理解（摄像头/屏幕）单独接入 | — | — | — | 挂到"眼睛/翻译"，非主线 |

**为什么不能"保留火山思思、让 MOSS 只当耳朵"**：MOSS-Live 是端到端语音模型，它的输出来自它自己的声码器，没有"只出文字不出声"的开关；能说的只有 `commentary.append` 让**它**说。所以"双声源"（MOSS 说话 + 火山说话）在一条会话里必然打架。要么接受 MOSS 音色，要么不做全双工。

---

## 五、方案 A 的目标架构

```
设备(Mac/iPhone，只采集+播放+本地VAD门)
   │  ws（沿用现有 gateway 协议，改为长连接）
   ▼
voice_gateway（:8765，唯一持 key 的进程）
   ├─ 声纹前置门 CAM++（1.5s 滑窗 / 0.3s hop）：非本人 → 上行替换为静音
   ├─ 设备仲裁 coordinate()：多设备合并成 1 条 MOSS 会话（MOSS 并发上限 1）
   ├─ MossLiveTransport（新）：上行 16k PCM / 下行 48k PCM→设备、回执、打断
   ├─ DelegationBridge（新，Python 移植 SDK 语义）
   │     session.delegation.created ──► Harness.run(objective, context, purpose)
   │                                      └─► JARVIS 大脑（同一 Hermes 引擎/时间线）
   │     session.thinking.append  ◄── 进度（静默，喂后续回答）
   │     session.commentary.append ◄── 可播报进度 / 最终结果（≤2000 字）
   └─ voice_ledger：input/output transcript、run_id/turn_id、打断、played_audio_ms 全量落 entries
降级通道：MOSS 开会话失败/容量满/断流 → 现有 半双工(百炼ASR→大脑→火山TTS) 30 秒内接管
```

**JARVIS 大脑侧不变**：委派来的 `objective + context(≤6 条)` 只是"这一轮问的什么"；真正的上下文、记忆、知识图谱、工具、审批全部由 JARVIS 从自己的账本补齐——这正好对应 Sir 的铁律"新功能必须并入同一个自思考/自操控体系，不能孤立存在"。

**人设由 JARVIS 运行时生成**：`persona.prompt`(≤8000) + `instructions`(累计 ≤16000) 用现成的 `voice_port.VoiceContext` 投影器填，不写死台词（现规矩：只有"让路追问""忙碌回执"两条系统台词可硬编码）。

---

## 六、必须解决的硬问题（逐条给解，含不能做的）

1. **音色**：MOSS 自己发声 → 只能用 MOSS 音色库或克隆音色。"爽快思思"不在 MOSS 侧。可选：①选 MOSS 现成音色（最快，但换声）；②用 `POST /v1/audio/voices` 克隆一个 Sir 认可的音色（**需 Sir 定夺并确认授权/条款**，不要拿第三方声音私自克隆）；③保持双声源混合（**否决**，打断逻辑无法自洽）。
2. **逐字保真**：委派结果是"提交给模型播报"，它会用自己的措辞说出来。人格金句、被骂时的固定回法可能被改写。对策：`instructions` 强约束"逐字播报优先"、结果控制在 ≤2000 字短句、**验收加一条硬指标**：`output.transcript.done` 与提交文本相似度 ≥0.9，否则该句改走火山通道（仅限单句，需先验证双通道不打架）。若这条做不到，"人格在 JARVIS"的体感会被削弱——必须在 P1 验收时如实报告，不能宣称"逐字"。
3. **声纹前置门（安全底线）**：全双工是持续上行，若不挡，旁人说一句 MOSS 就直接应答。必须在上行前用 CAM++ 滑窗判定，非本人帧替换为静音（低于能量阈，保住判停能力）。代价：MOSS 的"选择性注意/附和"被削弱（它听不到旁人）。这一步不做就不能上生产。
4. **并发 1 + 平台容量**：多设备必须由 `coordinate()` 合并成一条会话、owner 独占麦克风；断线用 `session_id + 同 user + 同创建选项` 恢复；开不起会话就降级到现有链路。**MOSS-Live 永远不能是唯一语音通道。**
5. **记忆不双写**：`memory_scope=session`（不要 `user`，避免 MOSS 侧记忆与 JARVIS 账本漂移）；MOSS 侧记忆当"会话内短期缓存"，唯一事实源仍是 `entries`。
6. **账本与审计**：新增 `voice_duplex_turn` / `voice_duplex_playback` / `record_interrupt`，带上 `run_id/turn_id/chunk_id`；打断记 `response.interrupted` + `played_audio_ms`。零缺口验收：每轮 input/output/播放回执三元组齐全。
7. **3D 形象口型**：`response.audio.context` 的块边界 + 每块 PCM 的 RMS → `on_audio_level`（`voice_port` 已留这个回调）；`input.speech.started/stopped` → 状态机；`output.transcript.updated` → 小字幕框。
8. **凭据**：`MOSS_API_KEY` 只在网关（`~/.jarvis/*.key`，0600），设备端零 key；网关仍不上公网（Tailscale）。
9. **回执纪律**：SDK 的写法里，回执 15 秒没到 = 整桥致命、不重发。Python 移植必须同样严格，且要把 SDK 的英文失败文案改成中文（失败也会被播报给 Sir）。
10. **别自己发明小脑**：委派执行器只能调同一个大脑入口（`/api/timeline/chat` 或 launcher）；不许为语音另起一套模型/记忆/工具权限（违反架构铁律 11-19）。

---

## 七、分阶段落地（每阶段都有可量化验收）

**P0 影子比对（1–2 天，零风险，不改产品行为）**
接一条只读 MOSS 会话，设备仍走现有链路。产出对比表：判停时延与误切率（vs `UtteranceGate`）、打断误报/漏报、拒识（旁人说话）准确率、首声延迟、ASR 文本差异（MOSS transcript vs 百炼）。
验收：≥50 条真实语料（含 Sir + 旁人 + 电视底噪 + 打断），数据落账可复算。

**P1 委派打通最小可用（单人、单设备、无视频）**
Python `DelegationBridge` + `MossLiveTransport` + 人设投影 + MOSS 音色；声纹门暂关（仅内网/单机）。
验收：10 个真实任务在对话中完成（查资料、读文件、控制设备各≥3），打断后可恢复原话题；账本三元组零缺口；逐字相似度报表。

**P2 生产门槛**
声纹前置门、多设备合并、降级演练（拔 MOSS → 现有链路 30 秒接管）、3D 口型/字幕、长任务进度播报（`in_progress` spoken）。红队：泄密/越权/旁路注入/回执风暴。

**P3 视听与翻译件**
摄像头/屏幕共享（Mac 屏 + iPhone 摄），`/v1/realtime/interpret` 做翻译件。

**验收指标（P2 门槛）**：首声 P50 < 700 ms；打断停止 < 300 ms；逐字相似度 ≥0.9 或明确登记不达标；每 100 轮零账本缺口；降级成功 3/3。

---

## 八、风险清单

- **Beta + 限时免费 + 并发 1 + "平台容量满可能开不了会话"** → 政策随时变，不能当唯一通道（这条写进设计，不是备注）。
- **人格体感**：模型复述改写 → 人格一致性下降（铁律要求人格在 JARVIS，需以相似度指标兑现）。
- **隐私**：全双工=近乎常开上行。必须本地 VAD 门 + 声纹门 + 明确的开始/结束，录音不落盘（现有"保留最近 40 段"策略要重新审）。
- **服务在国内（api.mosi.cn）**，合规比海外实时语音 API 简单；但仍有数据外发（音频给第三方），需 Sir 认可。
- **不要做的事**：①把 MOSS-Live 当唯一语音通道；②为它另建小脑/另建记忆；③未经授权克隆第三方声音；④在没有声纹门的公网/多人环境试跑。

---

## 九、证据索引（可复核）

- 模型页（能力、计费、并发 1、快照 ID）：<https://platform.moss.cn/docs/models/moss-live>
- 场景接入（会话流程、回执、打断）：<https://platform.moss.cn/docs/scenarios/moss-live>
- 接口参考（全部事件、工具、异步工具、后台委派、限额、错误码）：<https://platform.moss.cn/docs/reference/moss-live>
- SDK 源码（委派协议逐帧实现，本机核查：`/tmp/mosslive/package/sdk/index.mjs`，207 行；默认值见 `docs/sdk.md`）：`npm pack @mossai/mosslive@0.1.0`
- 音色克隆/列表：<https://platform.moss.cn/docs/scenarios/voice-clone>
- JARVIS 侧：`code/voice/voice_port.py`（接缝）、`code/voice/voice_live.py`（TimelineClient/打断）、`code/packaging/web_server.py:1123`（`/api/timeline/chat`）、`code/ARCHITECTURE.md`（进程与约束）、`code/voice/README.md`（网关与降级范式）
