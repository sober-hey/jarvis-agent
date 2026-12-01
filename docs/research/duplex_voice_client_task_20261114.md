# 给客户端 AI 的派活单（全双工语音客户端改造）

日期：2026-11-14 ｜ 发起：Hermes（服务端） ｜ 收件：客户端 AI ｜ 仓库根：`/Volumes/扩展硬盘/软件开发/JARVIS`（`仓库根/开发` 是同一目录的软链）

---

## 一句话任务

按交接包改造 Mac / iPhone 客户端，把 JARVIS 的语音入口做成"打开即弹语音通话、可随时打断"的全双工体验；**只改客户端，不动服务端**。

## 必读（按顺序）

1. `/Volumes/扩展硬盘/软件开发/JARVIS/code/docs/research/duplex_voice_client_handoff_20261114.md` —— 交接包 7 项，协议表在 §2，验收在 §7
2. `/Volumes/扩展硬盘/软件开发/JARVIS/code/docs/research/duplex_voice_client_contract_20261114.md` —— 契约：连续上行、AEC、回执、声纹门、通话 UI
3. `/Volumes/扩展硬盘/软件开发/JARVIS/code/docs/research/aec_library_research_20261114.md` —— AEC 选型与四个坑

## 你负责的五件事

1. **连续上行**：通话态下 20 ms 一帧、16 kHz、单声道 PCM16，静音也发；不再用旧的 `audio_commit` 逻辑。
2. **真 AEC**：Mac 用 `AVAudioEngine.inputNode.setVoiceProcessingEnabled(true)`；iPhone 用 `.playAndRecord + .voiceChat + setPrefersEchoCancelledInput(true)`；**MOSS 下行 PCM 必须用同一个 AVAudioEngine 的 player node 播放**，否则 AEC 没有参考信号。预热 300–500 ms、动态读格式、路由切换重建。
3. **播放回执**：`playback_chunk_played`（每块真正播完）、`playback_interrupted`（played_ms 误差 ≤150 ms）、`playback_completed`。
4. **端侧声纹门**：Mac 复用 CAM++（ONNX Runtime），iPhone 转 CoreML；只在 VAD 人声段推理；参考音 3 句 × 3 秒，只存 embedding 到 Keychain；判他人只发 `other_speaker`（不含音频）。
5. **通话 UI / 状态机**：打开客户端自动弹通话界面；状态严格跟服务端 `duplex_state` 走（connecting/listening/thinking/speaking/degraded_pending/degraded/ended）；收到 `degraded_pending` 弹两个按钮（切 cascade / 结束），10 秒不回自动结束。

## 不许改

- 服务端代码（`code/voice/duplex/**`、`voice_gateway.py`、`voice_ledger.py`）
- 协议字段名（以交接包 §2 为准；要改先提出来，服务端和客户端一起改）
- MOSS key 不落客户端；客户端不直连 MOSS

## 开发与联调顺序

1. 先用假网关（不需要 key、不消耗 MOSS）跑通 UI/传输/回执：
   ```bash
   cd /Volumes/扩展硬盘/软件开发/JARVIS
   .venv/bin/python3 code/scripts/duplex_fake_gateway.py --port 8770 --token dev-token
   ```
2. 接真实网关：服务端把 `voice_config.json` 的 `duplex.active` 改成 `mosslive`，或设 `JARVIS_VOICE_BACKEND=mosslive`
3. 先 Mac（AEC 可控）→ iPhone → 再开真实 MOSS 会话

## 验收（交回证据）

| 指标 | 门槛 |
|---|---|
| AEC ERLE（外放 2 m，中等音量） | ≥15 dB，交 far/mic/processed 三段 WAV |
| 自打断 | 0 次 / 100 轮 |
| 打断停止 | <300 ms |
| `playback_interrupted` 误差 | ≤150 ms |
| 声纹门 | 本人误拒 <2%，他人误放 <1% |
| 路由切换 | 1 秒内恢复、无自打断 |
| 老客户端兼容 | 不带 `duplex` 的 hello 行为不变 |

## 汇报与交接

- 每个小步骤开工前读 `/Volumes/扩展硬盘/软件开发/JARVIS/docs/SYSTEM_DEVELOPMENT_HANDOFF.md` 顶部 3 条；做完在顶部写 `[done]`（做了什么 / 证据路径 / 下一步）。
- 交付时给：分支/commit、TestFlight 或开发包、验收数据、未做项清单。
