> **协议口径已升级到 `duplex-v1.1`**：以 `duplex_voice_protocol_final_20261114.md` 为准；本文旧协议表/状态集合仅作背景，冲突处一律按 v1.1。

# 客户端交接包（7 项）— 全双工语音

日期：2026-11-14 ｜ 交给：客户端 AI ｜ 服务端状态：P0/P1/P2 完成（P1 真实 MOSS 会话 10/10，P2 468 passed）｜ 协议版本：duplex-v1.1

---

## 1. 契约

`code/docs/research/duplex_voice_client_contract_20261114.md` —— 必读。包含分工、连续上行、AEC、播放回执、端侧声纹门、通话 UI、验收标准。

## 2. 协议表（与契约一致，字段以此为准）

### 客户端 → 网关（JSON 文本帧）

| type | 字段 | 说明 |
|---|---|---|
| `hello` | `device_id, device_type, stream_pcm, duplex:{supported,aec,speaker_gate,max_frame_ms}` | 老客户端不传 `duplex` → 服务端走 cascade |
| `call_start` | — | 进入通话；服务端建/复用一个 MOSS 会话 |
| `call_end` | — | 挂断 |
| `audio` | `format:"pcm_s16le", sample_rate:16000, channels:1, data:base64` | 连续上行，20 ms 一帧；静音也发 |
| `playback_chunk_played` | `generation, chunk_id, played_ms` | 每块真正播完再发 |
| `playback_interrupted` | `generation, played_ms` | 用户打断/挂断时发，误差 ≤150 ms |
| `playback_completed` | `generation` | 整段播完（也可继续用旧 `playback_done`） |
| `duplex_mute` | `muted:bool` | 静音按钮，服务端转 `mic_state` 给 MOSS |
| `duplex_decision` | `decision:"cascade"\|"end"` | 收到 `degraded_pending` 后 10 秒内回 |

### 网关 → 客户端

| type | 字段 | 说明 |
|---|---|---|
| `duplex_state` | `state`：`connecting/listening/thinking/speaking/degraded_pending/degraded/ended`；`error?`、`options?`、`mode?`、`reason?` | 状态机唯一来源 |
| `user_transcript` | `text, final` | 小字幕框 |
| `assistant_transcript` | `text, final` | 小字幕框 |
| `audio` | `format:"pcm_s16le", sample_rate:16000, channels:1, generation, data:base64` | 下行音频 |
| `error` | `code`：`duplex_disabled/duplex_busy/persona_unavailable/hello_required` | 通话建立失败 |

**降级流程**：`degraded_pending` → 客户端弹两个按钮 → 回 `duplex_decision`；10 秒不回自动结束。选 `cascade` 后服务端回 `degraded mode=cascade`，**客户端必须从连续上行切回 VAD 模式**（这条是客户端责任）。

## 3. AEC 要求

- Mac：`AVAudioEngine.inputNode.setVoiceProcessingEnabled(true)`（macOS 10.15+）
- iPhone：`.playAndRecord` + `.voiceChat`，`setPrefersEchoCancelledInput(true)`，先查 `isEchoCancelledInputAvailable`
- **MOSS 下行 PCM 必须用同一个 AVAudioEngine 的 player node 播放**，否则 AEC 没有参考信号
- 预热 300–500 ms 静音；动态读 `outputFormat`；路由切换停播 300 ms 重建
- 细节与坑：`code/docs/research/aec_library_research_20261114.md`

## 4. 端侧声纹门

- Mac 复用 CAM++（ONNX Runtime，192 维）；iPhone 转 CoreML
- 只在 VAD 人声段推理（300 ms 内出结果），静音段直接放行
- 参考音 3 句 × 3 秒，只存 embedding 到 Keychain，原始音频用完即删
- 判为他人：**不上行音频**，只发 `other_speaker`（不含音频/文本）；误判给一次“点一下放行”
- 服务端保留兜底门，仅给旧客户端/手表，默认关闭

## 5. 假网关（不消耗 MOSS、不需要 key）

```bash
cd 仓库根/开发
.venv/bin/python3 code/scripts/duplex_fake_gateway.py --port 8770 --token dev-token
```

行为：`hello` → `listening`；`call_start` → `connecting`→`listening`；每 50 个 `audio` 帧回一条 `user_transcript` + `assistant_transcript` + 4 块 16 kHz 测试音 + `speaking`→`listening`；`call_end` → `ended`。用它先把 UI、音频管线、回执跑通。

## 6. 测试向量

- 100 句固定语料（70 中 / 30 英，含数字、航班号、中英混排）：`run/acceptance/duplex-p0-corpus-20261114/manifest.jsonl` + `wav/`
- AEC 验收工具：`code/voice/aec_eval.py`
  ```bash
  .venv/bin/python3 code/voice/aec_eval.py --far far.wav --mic mic.wav --processed processed.wav --from 1.0 --to 3.0 --json
  ```
  交回 far/mic/processed 三段 WAV，服务端复算 ERLE；合成自检：`--simulate --json`。

## 7. 验收清单（客户端侧）

| 指标 | 门槛 | 交付物 |
|---|---|---|
| AEC ERLE（外放 2 m，中等音量） | ≥15 dB | 三段 WAV |
| 自打断 | 0 次 / 100 轮 | 通话日志 + 账本对账 |
| 打断停止 | <300 ms | 埋点 |
| `playback_interrupted` 误差 | ≤150 ms | 与服务端发送时间对账 |
| 声纹门误判 | 本人误拒 <2%，他人误放 <1% | 50 本人 + 30 他人样本 |
| 路由切换 | 1 秒内恢复、无自打断 | 外放↔耳机各 10 次 |
| CPU/电量 | 10 分钟通话 iPhone 耗电 <8% | Instruments/系统截图 |
| 老客户端兼容 | 不带 `duplex` 的 hello 行为不变 | 回归录屏 |

## 联调顺序

1. 假网关跑通 UI/传输/回执（不需要服务端大脑）
2. 接真实网关：`duplex.active=mosslive`（或 `JARVIS_VOICE_BACKEND=mosslive`）
3. 先 Mac（AEC 可控）→ iPhone → 再开真实 MOSS 会话

## 服务端已知边界（客户端不用管，但会看到）

- 每用户并发 1 会话：第二台设备会收到 `duplex_busy`
- MOSS 快照 ID `moss-live-1.0-2026-11-02` 当前 503，服务端用稳定 `moss-live-1.0`
- 委派结果由 MOSS 复述，不保证逐字；字幕以 `assistant_transcript` 为准
