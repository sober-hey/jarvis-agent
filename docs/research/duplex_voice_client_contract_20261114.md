> **协议口径已升级到 `duplex-v1.1`**：以 `duplex_voice_protocol_final_20261114.md` 为准；本文旧协议表/状态集合仅作背景，冲突处一律按 v1.1。

# 全双工语音：客户端改造契约（交给客户端开发线）

日期：2026-11-14 ｜ 甲方（服务端）：Hermes ｜ 乙方：客户端开发线 ｜ 依据：Sir 11-14 决策——**客户端改造交给客户端线，Hermes 只做服务端**

本文件是双方接口契约。服务端按此实现传输与账本；客户端按此改造 Mac / iPhone。**协议字段改了要双方一起改，不能单方面动。**

---

## 0. 目标形态（Sir 定）

打开 JARVIS 客户端 → **语音通话界面自动弹出，像接/打电话** → 直接说话，可随时打断 → 挂断结束。
- **语音对话全部走全双工**（MOSS-Live 前台 + JARVIS 后台）。
- **文字输入、音频文件输入**仍走现有链路（百炼 ASR → 大脑 → 火山 TTS）。
- 通话态本身就是"对话窗口"：在通话里 = 对 JARVIS 说；挂断 = 结束。不再需要 5 分钟超时判断。

---

## 1. 分工

| 项 | 客户端线 | Hermes（服务端） |
|---|---|---|
| 连续上行、AEC、播放回执、端侧声纹门、通话 UI | ✅ | — |
| MOSS 连接、委派桥、provider 抽象、账本、降级 | — | ✅ |
| 协议字段定义与兼容 | 遵守 | ✅ 定义 |
| ERLE 验收工具 | 提供录音 | ✅ 已交付 `voice/aec_eval.py` |
| MOSS key 存储与校验 | 弹窗 UI（可选） | ✅ 已交付 `scripts/set_moss_key.py` + 服务端接口 |

---

## 2. 客户端必须做的五件事

### 2.1 连续上行（含静音）
- 通话态下，麦克风 20 ms 一帧、16 kHz、单声道、PCM16，**持续发送**；不说话时发静音帧。
- 不能再用"VAD 判定说完才上传"的旧逻辑；`audio_commit` / `audio_end` 在通话态不再发送。
- 本机 VAD 仍保留，只用于两件事：省电（静音段不做声纹推理）和状态显示。

### 2.2 回声消除（AEC）
- Mac：`AVAudioEngine.inputNode.setVoiceProcessingEnabled(true)`（macOS 10.15+），**MOSS 下行 PCM 必须用同一个 engine 的 player node 播放**（不能用 `afplay`/独立播放器）。
- iPhone：`AVAudioSession` 设 `.playAndRecord` + `.voiceChat`，`setPrefersEchoCancelledInput(true)`，先查 `isEchoCancelledInputAvailable`。
- 开麦前空播 300–500 ms 静音预热（Apple AEC 启动前几百毫秒不收敛）。
- 动态读取 `inputNode.outputFormat(forBus:0)`，不要写死声道/采样率。
- 路由变化（外放↔耳机↔蓝牙）：停播 300 ms、重建音频图、重新预热。
- 输出音量补偿：开启 voice processing 后音量会降，做一次响度标定。

### 2.3 播放回执（MOSS 的打断精度靠它）
新增三条上行消息：
```json
{"type":"playback_chunk_played","generation":G,"chunk_id":"...","played_ms":20}
{"type":"playback_interrupted","generation":G,"played_ms":137}
{"type":"playback_completed","generation":G}
```
- `playback_chunk_played`：每块**真正播完**再发，不能预发。
- `playback_interrupted`：用户打断/挂断时，报实际已播毫秒数（误差 ≤150 ms）。
- `playback_completed`：整段播完（等价现有 `playback_done`，服务端兼容两者）。

### 2.4 端侧声纹门（Sir 定：客户端做）
- Mac：`sherpa-onnx` CAM++（与 `voice/voice_speaker.py` 同权重，192 维，ONNX Runtime）。
- iPhone：同权重转 CoreML（16 kHz 单声道输入）。
- **只在 VAD 人声段推理**（约 300 ms 内出结果），静音段直接放行。
- 参考音：设备上录 3 句 × 3 秒；只存 embedding 到 Keychain（`kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`），原始音频用完即删。
- 判为他人：**不上行音频**，只发 `{"type":"other_speaker","generation":G}`（不含音频、不含文本）。
- 误判兜底：球体提示"是你吗？点一下放行"，用户确认后本通电话内放行。

### 2.5 通话 UI 与状态
- 打开客户端 → 通话界面自动弹出（像来电），显示球体 + 麦克风指示 + 挂断按钮。
- 状态机：`connecting / listening / thinking / speaking / muted / degraded / ended`，由服务端 `duplex_state` 事件驱动，客户端不自己猜。
- 挂断：发送 `{"type":"call_end"}`，等待服务端 `call_ended` 后再断开音频。
- 降级：收到 `duplex_state=degraded` 时，界面明确显示"已切回普通语音"，不要伪装成全双工。

---

## 3. 协议变更（客户端 ↔ 网关）

### 3.1 hello 增加能力声明（老客户端不传 → 服务端走 cascade）
```json
{"type":"hello","device_id":"...","device_type":"mac",
 "stream_pcm":true,
 "duplex":{"supported":true,"aec":"apple-voice-processing","speaker_gate":"on-device","max_frame_ms":20}}
```

### 3.2 新增上行
| type | 字段 | 说明 |
|---|---|---|
| `call_start` | `generation` | 进入通话态；服务端建/复用 MOSS 会话 |
| `call_end` | `generation` | 挂断；服务端结束会话、落账 |
| `playback_chunk_played` | `generation, chunk_id, played_ms` | 逐块回执 |
| `playback_interrupted` | `generation, played_ms` | 打断位置 |
| `playback_completed` | `generation` | 整段播完 |
| `other_speaker` | `generation` | 端侧声纹判为他人（无音频） |
| `duplex_mute` | `generation, muted` | 静音按钮（服务端发 `mic_state` 给 MOSS） |

### 3.3 新增下行
| type | 字段 | 说明 |
|---|---|---|
| `duplex_state` | `state` | `connecting/listening/thinking/speaking/degraded/ended` |
| `user_transcript` | `text, final` | 字幕（小框） |
| `assistant_transcript` | `text, final` | 字幕（小框） |
| `audio` | `format:"pcm_s16le", sample_rate:24000/16000, generation` | 下行音频（沿用现有帧结构） |
| `call_ended` | `reason` | 会话结束原因（正常/降级/错误） |
| `call_error` | `code` | 可展示的错误（中文一句话） |

**兼容原则**：所有新消息都是增量；老客户端只发 `hello` 不带 `duplex`，服务端走现有半双工链路，行为不变。

---

## 4. 音频格式与音质（双方约定）

- 上行固定：16 kHz / 单声道 / PCM16（客户端负责从硬件采样率转换）。
- 下行：优先 24 kHz PCM16（音质接近现在），客户端不支持则 16 kHz；服务端在 `media.configure` 里向 MOSS 申请对应采样率，避免二次重采样。
- 若必须 48k→16k：服务端做抗混叠抽取，不用 ffmpeg 逐块转码。

---

## 5. 客户端侧验收（服务端只认数据）

| 指标 | 门槛 | 交付物 |
|---|---|---|
| AEC ERLE（外放 2 m，中等音量） | ≥ 15 dB | far/mic/processed 三段 WAV，服务端用 `voice/aec_eval.py` 复算 |
| 自打断（被自己声音打断） | 0 次 / 100 轮 | 通话日志 + 服务端账本对账 |
| 打断停止 | < 300 ms | 客户端埋点 |
| `playback_interrupted` 误差 | ≤ 150 ms | 与服务端发送时间对账 |
| 声纹门误判 | 本人误拒 < 2%，他人误放 < 1% | 50 次本人 + 30 次他人样本 |
| 路由切换恢复 | 1 秒内，无自打断 | 外放↔耳机各 10 次 |
| CPU / 电量 | 通话 10 分钟，iPhone 耗电 < 8% | Instruments / 系统电量截图 |
| 老客户端兼容 | hello 不带 duplex 时行为不变 | 回归录屏 |

---

## 6. 交付与联调

1. 客户端线先给：能力声明字段、播放回执三条消息、`other_speaker`、通话状态机。
2. 服务端给：`duplex_state` 推送、音频帧、字幕、降级通知；联调环境用 `fake` provider（不消耗 MOSS 配额）。
3. 联调顺序：Mac 先通（AEC 可控）→ iPhone → 最后才开真实 MOSS 会话。
4. 需要客户端线提供：仓库地址、接口人、TestFlight/开发包分发方式、日志字段清单。

---

## 7. 服务端已交付（截至 11-14）

- `voice/aec_eval.py`：离线 ERLE/延迟/残余相关计算，含合成自检（6 个测试全绿）。
- `scripts/set_moss_key.py`：macOS 隐藏输入弹窗 → `~/.jarvis/moss.key`（0600），支持 `--status/--test/--delete`，key 不进日志。
- 待做（服务端）：`duplex/` 抽象层、MOSS provider、委派桥、账本 origin、降级链。
