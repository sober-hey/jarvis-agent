# MOSS-Live × JARVIS 融合实施规格（代码级）

日期：2026-11-14 ｜ 前置：`moss_live_fusion_research_20261114.md` ｜ 状态：待 Sir 批，未动生产代码

本文件只回答一个问题：**接到 JARVIS 的哪里、怎么接、改哪几个文件、按什么顺序。**

---

## 0. 一句话架构

`voice_gateway` 里**加一条后端**：设备仍然只连 JARVIS 的 8765，网关在内部另开一条 MOSS-Live WebSocket；上行 PCM 经声纹门后转发，下行 PCM 转成设备能播的帧。大脑调用路径**完全不变**（还是 `chat_launcher` / `POST /api/timeline/chat`），只是入口从"ASR 转写文本"换成"MOSS 委派任务"。

```
设备 ──ws──► voice_gateway ──ws──► MOSS-Live（前台：听/说/判停/打断）
                 │                        │
                 │   delegation.created   │
                 ▼                        │
          MossDelegationBridge ──► 大脑（chat_launcher / /api/timeline/chat）
                 │                        ▲
                 └── commentary.append ───┘（MOSS 用它自己的声音播报结果）
```

**不新增进程、不新增服务**：MOSS 连接属 `voice_gateway`，与现有进程同生共死。理由：key 只在网关、多设备仲裁在网关、账本在网关，多一个进程只会多一处状态不同步。

---

## 1. 为什么现有接缝还不够：要加第三种模式

`voice/voice_port.py` 现在只有两种：

| 模式 | 含义 | 谁说话 |
|---|---|---|
| `BRAIN` | 后端只当耳朵和嘴，逐字念 JARVIS 的回复 | 后端（逐字） |
| `NATIVE` | 后端自己答（低延迟） | 后端（自己组织语言） |

MOSS-Live 是第三种，必须新增 **`VoiceMode.DELEGATED`**：

- 闲聊由前台模型自己接（省一次大脑调用，延迟最低）；
- 需要查东西、动手、长任务时，把任务发给 JARVIS，结果由**模型用它自己的声音、自己的措辞**播报。

即："嘴是 MOSS 的，话是 JARVIS 的，但不保证逐字。" `VoiceMode.DELEGATED` 的验收指标就是逐字相似度（见 §8），不能假装它是 `BRAIN`。

**附带收益**：`voice_port.py` 里记的 `NATIVE` 模式历史缺口（"没有只记录不调模型的 timeline 端点"）在 MOSS 下**自动消失**——MOSS 自己会发 `input.transcript.done` 和 `output.transcript.done`，双方文本都拿得到，直接落账，不需要额外端点。

---

## 2. 文件级改动清单

### 新增（`code/voice/`）

| 文件 | 内容 | 估行 |
|---|---|---|
| `voice_mosslive.py` | `MossLiveConfig`（key 路径、model、voice_id、超时）、`MossLiveTransport`（一条 ws 的生命周期：attach → session.update → 上行/下行 → 回执 → 重连）、`MossLiveBackend(DuplexVoiceBackend, mode=DELEGATED)`、`MossDegraded(RuntimeError)` | 700–900 |
| `voice_moss_delegation.py` | SDK `createDelegationBridge` 的 Python 移植：任务去重、排队、ack 计时、取消宽限、`append()`（见 §4） | 250 |
| `voice_moss_tools.py` | 工具注册表 → `session.update.tools`；`response.function_call_arguments.done` 分发；`conversation.item.create` + `response.create` 回传 | 200 |
| `voice_moss_gate.py` | 声纹前置门：滚动 1.5 s PCM 缓冲 + CAM++ 打分 + 0.3 s 步进；非本人帧替换为静音 | 150 |
| `voice/tests/test_voice_mosslive.py` | 用假 ws 服务器跑事件序列：attach/更新/音频/打断/重连 | 400 |
| `voice/tests/test_voice_moss_delegation.py` | 契约测试：去重、ack 丢失、取消、超时、2000 字截断、中文失败文案 | 300 |

### 修改

| 文件 | 改什么 |
|---|---|
| `voice/voice_port.py` | 加 `VoiceMode.DELEGATED`；`BrainVoiceSink` 仍只接受 `BRAIN`；新增 `DelegationSink` 协议（`on_delegation(objective, purpose, context) -> str`） |
| `voice/voice_gateway.py` | ①`VoiceGateway.__init__` 加 `voice_backend` 参数（默认 `cascade`）；②`serve()` 里按开关装配 `MossLiveTransport`；③`ClientSession.receive()` 的 `audio` 分支：mosslive 时直接喂 transport，不再进 `commit()`；④新增 `ClientSession.push_moss_audio(pcm16k)`（复用现有 `send({"type":"audio","format":"pcm_s16le"...})` 分支，`voice_gateway.py:813`）；⑤`playback_done` → `transport.playback_completed(generation)`；⑥`gateway-status.json` 增 `voice_backend` / `moss_session_id` / `moss_reconnects` / `moss_degraded` |
| `voice/voice_ledger.py` | 新增 `record_duplex_turn(...)`：一条记录含 `run_id/turn_id/user_text/assistant_text/first_audio_ms/interrupted/played_audio_ms`；沿用 `entries` 唯一事实表 |
| `packaging/web_server.py` | 不改大脑入口；`/api/voice/status` 透出上面 4 个新字段（可选，只读展示） |
| `deploy/`（launchd + systemd） | 传 `MOSS_API_KEY_FILE=~/.jarvis/moss.key`、`JARVIS_VOICE_BACKEND=mosslive`；key 文件 0600，沿用 `voice_credentials.py` 校验 |

### 不动

`chat_launcher.py`、`chat_entry.py`、`inner_*`、`voice_volcengine.py`、`voice_dashscope.py`、`voice_speaker.py`（只被门调用）、设备端 App（协议不变，仍是现有 `audio` / `playback_done` 消息）。

---

## 3. 事件映射表（MOSS → JARVIS）

| MOSS 事件 | JARVIS 动作 |
|---|---|
| `session_attached` | 存 `session_id`；校验 `data.delegation=="client"`；status 置 `mosslive` |
| `session.updated` | `data.error` 非空 → 记 `config_rejected`，**不启用麦克风** |
| `voice_changed` | 记 `voice_id` 生效；失败退回默认音色并记日志（不阻断会话） |
| `input.speech.started` / `stopped` | 设备状态"在说/说完"，供 3D 形象与字幕 |
| `input.transcript.updated` / `done` | 字幕（覆盖式）；`done` → 声纹复核 + 落 `voice_user` |
| `output.transcript.updated` / `done` | 小字幕框；`done` → 落 `voice_assistant`（带 `run_id/turn_id`） |
| `response.audio.started` / `context` + 二进制 | `context` 存 `run_id/turn_id/chunk_id`；PCM 48k → 16k → `ClientSession.push_moss_audio()`；每块算 RMS → `on_audio_level`（口型） |
| `response.audio.done` | 等本地播放完再回 `playback.completed`（不能提前） |
| `response.audio.stop` | `ClientSession.interrupt()`：清播放队列、`generation += 1` |
| `response.ended`（`completed`/`aborted`/`failed`） | 关本轮；`failed` 记诊断，**不播报技术错误** |
| `response.interrupted` | 记 `record_interrupt` + `played_audio_ms` |
| `session.delegation.created` | `MossDelegationBridge.handle()` → 起任务 → 大脑 |
| `session.delegation.cancelled` | 取消该任务的 `asyncio.Task`；工具侧接收 `signal` 并停 |
| `response.function_call_arguments.done` | `voice_moss_tools` 分发；异步工具立刻回 `in_progress` 感 |
| `conversation.item.created` | 发 `response.create(call_ids=[...])` 续答 |
| `error` | 分两类：会话级 → 重连；请求级（`invalid_public_request` 等）→ 记日志继续 |

---

## 4. 委派桥必须照抄的语义（SDK 源码逐条核过）

1. **去重靠 `delegationId + JSON(任务签名)`**：同 ID 不同签名 → 冲突（`DELEGATION_CONFLICT`），同 ID 同签名 → 静默忽略（重连重放不重复执行）。
2. **回执 15 秒**：`session.thinking.appended` / `session.commentary.appended` 带 `data.client_event_id`；超时或 `error` 命中 → **整桥致命停止，不自动重发**。这条最容易写错：把"没回执"当成功会导致后台跑了两遍。
3. **写帧串行**：一条链（`asyncio.Queue` + 单 worker），进度帧不得并发写。
4. **进度 ≤600 UTF-8 字节**（按字节切，不按字符）；**结果 ≤2000 Unicode 字符**，超长先摘要。
5. **取消宽限 5 秒**：`session.delegation.cancelled` → 先 `task.cancel()`，5 秒内没结束就记 `CANCELLATION_UNCONFIRMED` 并丢结果。
6. **并发 1、排队 8、执行时限 600 秒**（可配；长任务 `0` = 不设限，但 MOSS 单次执行上限 120 秒的是**异步工具**，委派不受此限）。
7. **失败文案必须是中文**：SDK 默认 `"Task execution failed."` 会被模型念给 Sir 听，改成"这件事我没办成，原因我记下来了"。

---

## 5. 大脑侧怎么接（不改大脑）

`MossDelegationBridge.run(task)`：

```python
prompt = task.objective                     # ≤2000 字
if task.context:                            # ≤6 条 × 600 字
    prompt = "近期对话：\n" + "\n".join(f"{c.role}: {c.content}" for c in task.context) + "\n\n现在：" + prompt
text = await gateway.answer_text(prompt, source_channel="voice")   # 现有路径
return text[:2000]                          # 超长走 summarize
```

- 走的是**同一个** `chat_launcher` 会话与同一把模型锁（"语音优先"规则不变），不新开模型通道。
- `purpose == "reasoning"`（模型的内部推理请求）→ 结果用 `session.thinking.append`（静默），不播报。
- `purpose == "task"` → `session.commentary.append(status="completed")`（播报）。
- 任务期间每完成一个子步骤可 `reportProgress(text, spoken=False)`，让后续回答"知道"进度；只有值得打断用户的节点才 `spoken=True`。

**注意**：现有 `BrainBridge.answer()` 支持 `on_fragment` 流式喂 TTS。MOSS 模式下**不要**逐句 `commentary.append`——那会让它一句一句念，破坏全双工的节奏；只在最终结果时一次性提交（≤2000 字），中间用 `thinking.append` 静默。

---

## 6. 声纹门（生产前提）

```
上行 20 ms 帧 ──► 环形缓冲（保留最近 1.5 s）
                     │ 每 0.3 s
                     ▼
              CAM++ 打分（voice_speaker.py，阈值 0.35）
                     │
        ≥阈值 ──► 原帧转发           <阈值 ──► 同长度静音帧转发
```
- 保留静音帧而不是"不发"：MOSS 靠持续音频判停，断流会被当成掉线。
- 冷启动 1.5 秒（缓冲未满）按"暂不判定"处理，直接转发——否则第一句话会被吃掉；第一句话结束再用 `input.transcript.done` 复核，非本人则丢弃该轮并**不下发委派**（前台若已应答，属于已知风险，P0 影子阶段量化）。
- 阈值必须用 Sir 本人 + 克隆音 + 女声三类样本重新标定（现有 0.35 来自旧模型，不假设可迁移）。

---

## 7. 降级（MOSS 死了不能哑）

触发条件（任一）：
1. `attach_session` 5 秒无 `session_attached`；
2. 建连返回容量/限流错误；
3. 连续 2 次 `error` 属会话级；
4. 60 秒内没有任何 `response.audio.*` 而用户已说话（假死）；
5. ack 致命停止。

动作：`moss_degraded=true` → 关闭 MOSS 连接 → `ClientSession` 切回现有 `commit()` 链路（百炼 ASR → 大脑 → 火山 TTS），设备**无感**（同一条 ws、同一套消息）。恢复：指数退避，10 分钟半开重试一次；成功后回切。与 `FailoverSpeech` 的 sticky+冷却语义一致，不发明第二套。

---

## 8. 验收（可量化，缺一不算过）

| 指标 | 门槛 | 怎么测 |
|---|---|---|
| 首声延迟（用户说完 → 设备第一个音频帧） | P50 < 700 ms | 账本 `first_audio_ms`，≥100 轮 |
| 打断停止（`response.audio.stop` → 设备静音） | < 300 ms | 客户端埋点 |
| 判停误切 | 比现 `UtteranceGate` 低 | P0 影子同语料对比 |
| 逐字相似度（提交文本 vs `output.transcript.done`） | ≥0.9，否则单独登记 | 每轮算，出周报 |
| 账本完整 | 每 100 轮零缺口（user/assistant/playback 三元组） | 账本查询 |
| 声纹门 | 旁人误应答 0 次（≥30 次注入） | 红队脚本 |
| 降级 | 3/3 成功，切回 <30 s | 断网演练 |

---

## 9. 顺序与工作量

| 阶段 | 内容 | 人日 |
|---|---|---|
| P0 | 影子比对脚本（只读，不接管）：接一条会话、录双方 transcript、出对比表 | 1–2 |
| P1 | `voice_mosslive.py` + `voice_moss_delegation.py` + 人设投影 + 单设备灰度 | 4–6 |
| P2 | 声纹门、多设备合并、降级、口型/字幕、账本字段 | 3–4 |
| P3 | `voice_moss_tools.py` 全量工具、视频、同传件 | 3–5 |

P1 完成即可"用 MOSS 的声音跟 JARVIS 干活"，P2 才能进生产（声纹门是硬门槛）。

---

## 10. 这个方案里最容易翻车的三处

1. **音频格式**：设备播 MP3（`format:"mp3"`），MOSS 下 48 kHz PCM。先在 `media.configure` 里问能不能直接要 16 kHz（能则零转码）；不能就用 numpy 3:1 抽取（有抗混叠滤波），**不要**为每块调 ffmpeg——那会把首声延迟吃掉 100–300 ms。
2. **回执与打断的时序**：`response.audio.done` ≠ 播完。提前回 `playback.completed` 会让模型以为说完了，接着说话时会被自己的回声打断。必须等播放器真实回调。
3. **人格被改写**：模型复述会丢 JARVIS 的"人味"。`instructions` 里明确"以下是要转达的原话，逐字说出，不要改写、不要加解释"，并在 P1 用 20 条典型台词做人肉比对；不达标就得让 Sir 决定是接受改写还是只在"需要逐字"的场合切回火山单句。
