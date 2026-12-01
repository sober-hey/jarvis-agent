# voice/ — 语音子系统（已隔离）

这一层是 JARVIS 的耳朵和嘴：把设备上的音频变成文字、把大脑的回答变成声音、
在多人环境里分清谁在说话。**它与 `packaging/` 下的产品主体分开存放**，
目的是让语音链路的改动、评审和替换不牵动主程序。

## 目录

| 文件 | 职责 |
|---|---|
| `voice.py` | 语音基础能力：WAV 读写与分块、ASR 后端抽象、`VoiceConfig`、`speak_stream()` 播放入口、`self_evaluate()` 自检钩子 |
| `voice_gateway.py` | WebSocket 网关（默认 8765）：设备接入、鉴权、一轮对话的状态机、让路逻辑、TTS 分发 |
| `voice_port.py` | 端口协议：`VoiceContext` / `VoiceEventSink` / `BrainVoiceSink` / `SpeakPriority` / `VoiceMode` |
| `voice_live.py` | 实时双向链路：流式 ASR → 大脑 → 流式 TTS，含打断与轮次切换 |
| `voice_stream_tts.py` | 流式合成基座：`SentenceBuffer`（按句切分）、`StreamingTTS` 抽象 |
| `voice_dashscope.py` | 阿里百炼适配器：ASR（含情绪）与 CosyVoice 流式合成 |
| `voice_volcengine.py` | 火山引擎适配器：`seed-tts-2.0` 双向流式合成（当前默认 TTS），`timbre_fx` 贾维斯金属音色处理（默认关闭，手动可选） |
| `voice_piper.py` | 语言路由：回复文本是英文就用 Piper 的贾维斯克隆音，是中文就用现有思思音色；`PiperWorkerClient`/`PiperSpeech` 管理独立 venv 里的常驻 `piper_worker.py` 子进程 |
| `piper_worker.py` | 跑在 `~/.jarvis/piper-venv`（非主 `.venv`）里的常驻 Piper 合成进程，stdin/stdout 上的小协议，只依赖标准库 + `piper` 包 |
| `voice_sensevoice.py` | 本地 SenseVoice ASR：云端识别失败/超时兜底（`ASRFallback`）+ 可选并行情绪/声音事件补充；标签解析（`parse_sensevoice_output`）；`SenseVoiceWorkerClient` 管理常驻 `sensevoice_worker.py` 子进程 |
| `sensevoice_worker.py` | 跑在主 `.venv`（`sherpa-onnx` 是 `pyproject.toml` runtime extra 的常规依赖，不像 Piper 需要隔离 venv）里的常驻 SenseVoice 识别进程，stdin/stdout 上的小协议 |
| `voice_credentials.py` | 共享的 owner-only（0600/属主/防符号链接）凭据文件读取校验，`voice_gateway`/`voice_dashscope`/`voice_stream_tts`/`voice_volcengine` 四处密钥读取统一复用 |
| `voice_speaker.py` | 声纹识别（sherpa-onnx CAM++，192 维），判定是不是 Sir 本人在说话 |
| `voice_ledger.py` | 语音账本：每次用户说话/助手回应落 `inner_loop` 的 `entries`，供审计与画像 |
| `voice_xiaoai.py` | 小爱音箱控制（外部设备通道，非主链路） |
| `tests/` | 上述模块的测试（213 passed） |

## 怎么跑

```bash
# 单元测试（不需要真实设备、不需要联网）
PYTHONPATH=voice:packaging .venv/bin/python3 -m pytest voice/tests -q

# 本机启动网关
PYTHONPATH=voice:packaging .venv/bin/python3 voice/voice_gateway.py \
  --token-file ~/.jarvis/voice-gateway.token \
  --config ~/.jarvis/config.json \
  --brain-key ~/.jarvis/api.key \
  --data-dir ~/.jarvis/loop-data \
  --log ~/.jarvis/voice-gateway.log

# 一次性：装英文 Piper 贾维斯音色（独立 venv + 下模型 + 自检），见 scripts/README.md
scripts/install_piper_voice.sh

# 一次性：装本地 SenseVoice 识别模型（云端识别兜底 + 情绪/声音事件补充）
scripts/install_sensevoice.sh
```

macOS 上由 launchd 的 `com.jarvis.voice-gateway` 拉起，启动脚本 `~/.jarvis/run_voice_gateway.sh`；
Linux 上由 `deploy/systemd/jarvis-voice-gateway.service` 拉起。两者的 `PYTHONPATH`
都必须同时包含 `voice/` 和 `packaging/` —— 语音层要读 `packaging/inner_loop.py` 的账本。

## 与主程序的关系

- **依赖方向是单向的**：`voice/` 可以 import `packaging/`（`inner_loop`、`device_routing` 等），
  反过来只有 `packaging/web_server.py` 为了显示网关状态按需加载 `voice_gateway`。
- 主程序**没有语音 SDK 也必须能跑**：`web_server` 里对 `voice_ledger` / `voice_gateway`
  的引用都是可选导入，缺失时降级而不是崩。
- 网关是独立进程，主程序挂掉不影响已建立的音频会话，反之亦然。

## 客户端

语音的另一半在设备端，不在这个目录里：

| 端 | 位置 | 负责什么 |
|---|---|---|
| Mac | `apps/mac/JarvisMac/Sources/JarvisIntegration/` | `MicrophoneCapture`（VPIO 采集）、`UtteranceGate`（自适应端点检测：标定底噪、分档静音、预卷、观察窗）、`AudioCapture` |
| Mac | `apps/mac/JarvisMac/Sources/JarvisAudio/` | 播放与音频会话 |
| Mac | `apps/mac/JarvisMac/Sources/JarvisTransport/` | WebSocket 传输与重连 |
| Mac | `apps/mac/Modules/Activation/` | 唤醒词、响指/拍手手势检测 |
| iPhone | `apps/ios/JarvisVoice/` | 点球体说话，已移除唤醒词；`SpeechGate` 固定门限 |
| Watch | `apps/watchos/JarvisWatch/` | 球体界面与录音触发 |

客户端与服务端的接口是 `voice_gateway.py` 里定义的 WebSocket 消息（音频帧、`playback_done`、
`tts_failed` 等），协议细节见 `docs/guides/VOICE.md`。

## 已知边界

- 端点检测两端规则不同：Mac 用自适应 `UtteranceGate`（标定底噪、分档静音、观察窗、预卷），
  iOS 用固定门限 `SpeechGate`（900ms 静音 + 25s 上限）。这是刻意的，不要强行统一。
- 声纹阈值 0.35 来自三类声音的实测间隔（本人参考 1.000、克隆音 0.619、女声 0.030），
  换模型或换麦克风要重新标定。
- 让路逻辑：检测到非本人说话就不转写不回答，最后一次人声后 20 秒自动问
  「Sir，您沟通完了吗？还需要我跟您继续汇报吗？」。
- TTS 跨供应商故障切换：`voice_gateway.FailoverSpeech` 包装火山（主）/百炼（备），采用
  sticky 游标——当前供应商一块音频都没产出就失败（异常或空输出）才换下一个；主供应商失败后
  进入 300 秒冷却，冷却期满后下一句先半开重试主供应商，成功就切回；半开重试有单独的首包
  截止（火山 jarvis 音色/百炼 REST 4.5 秒，火山 none 3 秒），超时记失败、这句改由备选说。
  首块音频产出即提交切换（被打断也算数）；90 秒合成截止前一块音频都没有，算该供应商失败，
  用户打断/断线不算。已经向客户端发出过音频
  的那句话失败后绝不换供应商重播；本地背压（百炼在途请求满 `speech_busy`）不算供应商故障、
  不触发切换。当前供应商/切换次数/音色是否生效写在 `gateway-status.json` 的 `tts_active` /
  `tts_failovers` / `timbre_applied`。默认开启，`voice_gateway --tts-fallback` /
  `--no-tts-fallback` 可控。启动时预检火山 key，不可用会记一条
  `volcengine_key_unavailable reason=<key_missing|key_file_unsafe|key_file_unreadable>`。
- 贾维斯音色：`voice/voice_config.json` 的 `timbre_fx`（`"none"`/`"jarvis"`，默认
  `"none"`）控制火山 TTS 是否过 FFmpeg 金属滤镜链（移植自 GDDXX-Jarvis，MIT 许可），
  链尾 +13 dB 响度补偿再限峰，按原采样率/声道/码率重编码、不写 ID3/Xing。ffmpeg 查找顺序：
  `JARVIS_VOICE_FFMPEG` → PATH → `/opt/homebrew/bin` → `/usr/local/bin` → `/usr/bin`，
  启动日志 `timbre_fx mode=… ffmpeg=found|missing`。缺失/超时/失败都退回未处理的原声，
  不会导致无声。`jarvis` 要整段缓冲后处理，首包要等整段合成完；`none`（默认）原样流式转发，
  即思思的原声。这条滤镜链仍保留代码，作为手动可选项（Sir 想让中文也套贾维斯音色时改配置
  即可），不是默认行为。
- 按语言切语音：Sir 用英文说话、JARVIS 的回复就是英文时，用 Piper 的贾维斯克隆音
  （`voice/voice_piper.py` 的 `LanguageRoutedSpeech`）；回复是中文时，用现有思思音色
  （火山/百炼 `FailoverSpeech`，不经过 `timbre_fx`）。判定依据是回复文本本身里 CJK 字符
  与拉丁字母的比例（CJK 字符数 ≥ max(2, 15%×总字母数) 才算中文），不是 Sir 的输入语言。
  Piper 不装进主 `.venv`（`uv sync --frozen` 会把它删掉）：装在独立 venv
  `~/.jarvis/piper-venv`（见 `scripts/install_piper_voice.sh`），网关通过常驻子进程
  `voice/piper_worker.py` 调用，一次一句，超时（15 秒）/崩溃就 kill 掉重启（带退避）。
  Piper 没装好、或某一句在出第一块音频前失败，都静默改用思思念这句（只在网关启动与第一次
  降级各记一条日志，不是每句都刷）；已经开始播的句子失败则照常报错，不会半路换音色。
  网关状态 `gateway-status.json` 多一个 `english_voice_ready` 字段。
- 云端识别兜底：`voice/voice_sensevoice.py` 的 `ASRFallback` 挂在 `BailianSpeech.transcribe()`
  前面——云端识别（百炼 `qwen3-asr-flash`）失败/超时（默认 8 秒，`voice_config.json` 的
  `asr_fallback_timeout_seconds` 可改）就改用本地 SenseVoice 识别同一段音频，不重复识别两次。
  模型/依赖缺失、或 `asr_fallback: "none"` 时完全不插入任何新逻辑，云端失败照旧直接报错。
  本地识别跑在常驻子进程 `voice/sensevoice_worker.py`（主 `.venv`，`sherpa-onnx` 是
  `pyproject.toml` runtime extra 的常规依赖，与声纹 CAM++ 共用同一套依赖，不像 Piper 需要隔离
  venv），一次一句，超时/崩溃就 kill 掉重启（带退避），不阻塞事件循环。情绪（HAPPY/SAD/…）和
  声音事件（Laughter/Applause/BGM/…）标签由 `parse_sensevoice_output` 从 SenseVoice 原始输出中
  解析出来，绝不混进转写文字，落进与云端 `emotion` 字段同一位置（`voice_user` 账本的
  `emotion`/`events`）。`asr_affect: "sensevoice"`（默认关）开启时，云端识别成功也并行跑一次
  本地模型，只借情绪/事件标签，绝不用本地文字替换云端文字；CPU 成本约等于每句多跑一次本地解码，
  默认关闭正是因为这个成本。网关状态 `gateway-status.json` 多两个字段：`asr_active`
  （`"cloud"`/`"local"`，最近一次用了哪个引擎）与 `asr_fallbacks`（累计兜底次数）。模型装法见
  `scripts/install_sensevoice.sh` 与 `docs/guides/OPTIONAL_COMPONENTS.md` 第 2 节。
