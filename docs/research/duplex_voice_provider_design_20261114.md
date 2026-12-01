# 全双工语音后端插件化设计（不绑定 MOSS-Live）

日期：2026-11-14 ｜ 状态：待 Sir 批 ｜ 关系：`moss_live_integration_spec_20261114.md` 的上位设计，MOSS-Live 降为"第一个驱动"

---

## 0. 结论

可以，而且应该这么做。但**不能照着某一家厂商的协议抽象**——照协议抽象，换一家就得重写。要照**能力**抽象：

任何全双工语音 API，剥掉协议外壳，只剩四个能力位：

| 能力位 | 含义 | 决定了什么 |
|---|---|---|
| `native_reply` | 它自己能答（不需要外部大脑） | 闲聊是否要过 JARVIS 大脑 |
| `verbatim_tts` | 能逐字念给定文本 | 人格台词能不能保真 |
| `delegation` | 能把长任务外包给宿主执行器 | 复杂任务怎么接 |
| `tools` | 宿主注册的工具可被调用（同步/异步） | 轻操作怎么接 |

再挂三个可选项：`server_vad`（服务端判停）、`video_in`（摄像头/屏幕）、`interpreter`（同传）。

**上层只认这四个位，不认厂商名。** 三种交互形态由能力组合自动决定：

- 只有 `native_reply` → `NATIVE`（它自己答，JARVIS 只记账）
- 有 `native_reply + delegation` → `DELEGATED`（MOSS-Live 走这条：闲聊它接，干活给 JARVIS）
- 没有 `native_reply`，只有 `verbatim_tts` → `BRAIN`（现有级联链路就是这种："后端只当嘴"）

以后接任何一家，只写"差异映射表"，不碰大脑、不碰账本、不碰设备协议。

---

## 1. 目录与拆分

```
code/voice/duplex/
    __init__.py
    base.py          # DuplexProvider 协议、CapabilitySet、归一化事件、VoiceEvent 枚举
    registry.py      # register(name, factory) / active() / switch() / status()
    router.py        # 能力组合 → VoiceMode（NATIVE/DELEGATED/BRAIN）+ 降级链
    contract.py      # 所有 provider 必须通过的契约测试基类
    providers/
        mosslive.py  # 第一个驱动（原 voice_mosslive.py 的内容）
        fake.py      # 本地假 provider：无网络，跑契约测试与 UI 演练
```

`voice_gateway` 只依赖 `duplex.base` + `registry`，不再 import 任何厂商模块。原来计划里的 `voice_moss_tools.py` / `voice_moss_gate.py` 保留在 `voice/`（它们与厂商无关：工具执行、声纹门都是 JARVIS 侧的通用件）。

---

## 2. 抽象接口（Python Protocol）

```python
class DuplexProvider(Protocol):
    name: str                              # "mosslive" / "openai_realtime" / ...
    capabilities: CapabilitySet            # 见上面四个位 + 三个可选项

    async def open(self, cfg: ProviderConfig, persona: Persona) -> None: ...
    async def close(self) -> None: ...

    def send_audio(self, pcm16k: bytes) -> None: ...     # 16k/单声道/PCM16，永远是这一个格式
    def send_video(self, jpeg: bytes) -> None: ...        # 不支持则 raise Unsupported
    async def set_voice(self, voice_id: str) -> None: ...
    async def speak(self, text: str, *, verbatim: bool) -> None: ...
    async def cancel_speech(self) -> None: ...
    async def ack_playback(self, chunk_id: str, played_ms: int | None) -> None: ...

    def events(self) -> AsyncIterator[VoiceEvent]: ...
```

**边界铁律**：上层只喂 16 kHz PCM16、只收 16 kHz PCM16。任何重采样、编码、48k/24k、AAC/MP3 全部关在 provider 内部。这条定死，换厂商时上层零改动。

---

## 3. 归一化事件（厂商协议翻译成这一套）

| 归一化事件 | 字段 | MOSS-Live 对应 |
|---|---|---|
| `SpeechStarted` / `SpeechStopped` | `at` | `input.speech.started/stopped` |
| `UserTranscript` | `text, final, turn_id` | `input.transcript.updated/done/revised` |
| `AssistantTranscript` | `text, final, run_id` | `output.transcript.updated/done` |
| `AudioChunk` | `pcm16k, run_id, chunk_id, seq` | `response.audio.context` + 二进制 |
| `SpeechDone` | `run_id, reason(reply_done)` | `response.audio.done` |
| `BargeIn` | `run_id, played_ms` | `response.audio.stop` / `response.interrupted` |
| `TurnEnd` | `run_id, status(completed/aborted/failed)` | `response.ended` |
| `ToolCall` | `call_id, name, args, mode(sync/async)` | `response.function_call_arguments.done` |
| `DelegationRequest` | `id, objective, purpose, context, deadline` | `session.delegation.created` |
| `PlaybackAckNeeded` | `chunk_id` | 需要 `playback.chunk.completed` |
| `ProviderError` | `code, severity(session/request/fatal)` | `error` |

厂商专有事件不丢：`VoiceEvent.extras: dict` 原样带出，只落 debug 日志，主流程不依赖。

---

## 4. 配置与切换

`voice_config.json` 新增（不破坏现有字段）：

```json
"duplex": {
  "active": "mosslive",
  "fallback": ["mosslive", "cascade"],
  "providers": {
    "mosslive": {
      "key_file": "~/.jarvis/moss.key",
      "model": "moss-live-1.0",
      "voice_id": "<voice_id>",
      "memory_scope": "session",
      "max_result_chars": 2000,
      "delegation": {"enabled": true, "timeout_ms": 600000}
    }
  }
}
```

规则：

1. **只在会话边界切**。当前一轮播完（`TurnEnd`）才生效，绝不 mid-turn 换后端——半句话换嗓子是灾难。
2. **`active` 可运行时改**：`POST /api/voice/backend {"provider":"..."}`（仅本机 + 设备 token）。写 `gateway-status.json` 的 `duplex_active`、`duplex_capabilities`、`duplex_fallbacks`。
3. **可按设备路由**：Mac 走 `mosslive`（网好、要全双工），手表走 `cascade`（省电、链路短）。落在 `device_routing` 里，不新增机制。
4. **降级链是列表不是硬编码**：`fallback: ["mosslive","cascade"]`，按序试探，各自有冷却（沿用 `FailoverSpeech` 的 sticky + 300 秒 + 半开重试）。
5. **没配 key / 没装依赖 = 该 provider 不可用**，`capabilities()` 返回空，路由自动跳过，不影响启动。

---

## 5. 契约测试（防"换一家就崩"的唯一手段）

`contract.py` 定义一套与厂商无关的用例，所有 provider 必须过：

1. 开会话 5 秒内 `open()` 返回；配置被拒时抛 `ConfigRejected`（不是静默继续）。
2. 送 3 秒 16k PCM → 至少收到 1 个 `AudioChunk`，且 `pcm16k` 长度是 320 字节整数倍。
3. 打断：`cancel_speech()` 后 300 ms 内不再有该 `run_id` 的 `AudioChunk`，且收到 `BargeIn`。
4. 回执：`PlaybackAckNeeded` 必须能被 `ack_playback` 应答；不应答时 provider 不得自说自话往下播。
5. 错误分级：会话级错误 → `ProviderError(severity=session)` 且可重连；请求级 → 不影响后续轮次。
6. 关闭幂等：`close()` 两次不抛异常，不泄漏 task。
7. 能力声明与实际一致：声明 `delegation` 就必须能收 `DelegationRequest`；不声明就永远收不到。

`fake.py` 是基准实现：CI 里不联网就能跑全套。新接一家厂商的验收 = `契约全绿 + 差异映射表 + 1 段真实联调录音`。

---

## 6. 每家厂商的"差异映射表"长什么样（接入时填）

| 维度 | MOSS-Live | 待填（下一家） |
|---|---|---|
| 鉴权 | `Authorization: Bearer` 握手头 | |
| 上行格式 | 16k PCM16，需持续送静音 | |
| 下行格式 | 48k PCM16 → provider 内转 16k | |
| 判停在谁 | 服务端（靠静音） | |
| 音色 | `change_voice(voice_id)`，可克隆 | |
| 逐字念文本 | 不能，只能让它"播报" | |
| 委派 | `delegation:{type:'client'}` | |
| 工具 | `session.update.tools`，sync/async | |
| 回执 | `playback.chunk.completed` 等 | |
| 会话恢复 | 同 `session_id` + 同 `user` | |
| 并发/计费 | 1 会话/用户，Beta 限免 | |

**填不出这张表的厂商，就是还没接明白**——这张表本身就是接入验收物。

---

## 7. 对原计划的影响

| 项 | 原计划 | 插件化后 |
|---|---|---|
| MOSS 接入工时 | 4–6 人日 | 不变（协议实现本来就这些活） |
| 抽象层 + 契约测试 | 无 | +3 人日（一次性） |
| 接第二家 | 重写 4 个文件 | 1–3 人日（只写差异映射） |
| 换后端风险 | 高（代码与厂商耦合） | 低（契约测试兜底） |
| 大脑/账本/设备 | 不受影响 | 不受影响 |

结论：**多花 3 人日，买"以后换任何一家都不动主体"**。这笔账值。

---

## 8. 顺序建议（在原 P0/P1 之间插一步）

- **P0 影子比对**（不变，1–2 天）：只需 MOSS 一家，出数据。
- **P0.5 抽层**（2–3 天）：`duplex/base.py` + `registry.py` + `fake.py` + 契约测试；把 P0 的影子脚本改写成第一个 `mosslive` provider（代码量几乎不变，只是位置换了）。
- **P1 委派打通**（4–6 天）：在 provider 上实现 `delegation` 与 `tools`。
- 之后 P2/P3 不变。

这样从第一行生产代码起就是插件化的，不会出现"先写死 MOSS、以后再重构"的返工。
