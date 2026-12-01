# 语音链路操作手册

用于排查「说了没反应 / 听不到声音 / 只有一句就断 / 别人说话它也答」这类问题。
先按下面顺序取三条证据，再动手改代码。

## 一、先取证（不要一上来改代码）

```bash
# 1) 网关在看什么（每轮都有这些行）
grep -v arbitrate ~/.jarvis/voice-gateway.log | tail -30
```

关键日志行与含义：

| 日志 | 含义 |
|---|---|
| `hello device=… device_type=…` | 设备握手成功 |
| `audio_commit … pcm_bytes=N generation=G` | 收到一句话，N 字节能算出时长（16k×2 字节/秒） |
| `speaker_score … score=0.xx owner=true/false mode=enforce` | 声纹判定；`owner=false` 会在别人说话时让路 |
| `asr_text … chars=N text=…` | 识别结果 |
| `asr_filler` | 只有「嗯/呃/啊」，按设计不回答 |
| `turn_timing … asr_ms brain_ms answer_chars` | 识别与思考耗时 |
| `tts_first_chunk … ms=` / `tts_timing … frames_sent=N status=success` | 语音合成首包与总量 |
| `tts_mode=fallback` | **不是失败**：表示走 MP3 分块通道（火山适配器不实现 PCM 流）。`tts_mode=stream` 才表示走 PCM 流式。运维看到 fallback 不要当成降级报警 |
| `playing_stale_reset` | 上一轮播放回执丢了，已自动清标志 |
| `conversation_ended` | 让路结束，播了那句追问 |

```bash
# 2) Mac 客户端在干什么（沙盒容器内）
tail -50 ~/Library/Containers/com.jarvis.macos/Data/Library/Logs/JARVIS/mac-events.jsonl
```

事件名：`capture`（含 sample_rate）、`vad_audio_end`、`mp3_received`、`player_playing`、
`player_finished`、`playback_done`、`stale_response_discarded`、`error`。

```bash
# 3) 拍手/响指到底听到了什么（原始冲激数据）
tail -20 ~/.jarvis/mac-gestures.jsonl
```

每行是一次冲激候选：`clap` / `snap`（dBFS）、`cf` / `sf`（频段能量占比）、`crest`（尖峰比）。
判定阈值在 `GestureDetector.swift`：clap −38 dBFS、snap −36 dBFS、突升 ≥4 dB、尖峰比 ≥2.0。

## 二、常见故障对照

| 现象 | 先看 | 常见原因 |
|---|---|---|
| 点球体没反应 | 网关 `hello` + `audio_commit` | 没连上网关；或麦克风权限被拒（Mac 事件日志里有 `error`） |
| 说完了没识别 | 有没有 `audio_commit` | 客户端 VAD 没判定说完（噪声底噪标定问题，看 `mac-gestures.jsonl` 的底噪） |
| 识别到但不回答 | `speaker_score owner=false` | 声纹把你判成别人了；用 `~/.jarvis/utterances/` 里的真实录音重建参考 |
| 回答只有一句就断 | `tts_timing frames_sent` 与客户端 `player_finished` | 服务端发完了但客户端播放被中断（旧版是插话打断，新版播放期不收音） |
| 声音小/音量乱跳 | 是否走引擎播放 | 回复必须从采集引擎的播放节点出声，独立播放器不在回声消除总线上 |
| 别人说话它也答 | `speaker_score` | 声纹阈值或参考音质量；先把 `mode=enforce` 打开并确认参考音是本人 |
| 连不上、反复"尝试下一个地址" | `listening hosts=` | 只绑了 127.0.0.1（启动时 Tailscale/局域网地址还没就绪，已有 10 秒重绑） |

## 三、一键体检

```bash
python3 scripts/healthcheck.py          # 端口、设备连接、心跳、库体积、磁盘、RSS
python3 scripts/healthcheck.py --json   # 给告警系统用
```

## 四、改参数之前先仿真

一句话切分（何时算说完）的规则在 `apps/mac/JarvisMac/Sources/JarvisIntegration/UtteranceGate.swift`，
iOS 对应 `apps/ios/JarvisVoice/JarvisVoice/Core/AudioPrimitives.swift` 的 `SpeechGate`。

改完必须跑仿真，16 种说话方式要全过：

```bash
cd apps/mac/JarvisMac
swiftc -O Sources/JarvisIntegration/UtteranceGate.swift Tests/UtteranceSimulation/main.swift -o /tmp/gate_sim
/tmp/gate_sim
```

## 五、当前参数与出处

| 参数 | 我们 | 参考 |
|---|---|---|
| 常规结束静音 | 0.9 s | 豆包 `end_window_size` 推荐 800–1000 ms |
| 短句结束静音 | 1.4 s | 豆包端到端 `end_smooth_window_ms` 默认 1500 ms |
| 长独白结束静音 | 0.8 s | 豆包语义 VAD 无法判定时 700 ms |
| 结束观察窗 | 0.5 s | 豆包句末标点 300 / 逗号 400 / 无法判定 700 ms |
| 开口预卷 | 300 ms | OpenAI Realtime `prefix_padding_ms` 默认 300 ms |
| 回复后待续窗口 | 25 s | Google 约 8 s、Alexa 5–8 s、小爱 15 s 量级 |

## 六、已知限制

- 没有可用的回声消除证据前，播放期间不收音（半双工）；要它停只能点菜单栏。
- 声纹参考来自本机近讲录音；换房间、压低嗓子可能被判成他人，需要重新录参考。
- 语音识别目前只有百炼可用，火山识别未开通（会返回 403 `requested resource not granted`）。

## 七、边想边说（流式 TTS）

**默认开启**，只对开了 PCM 流式播放（hello 里 `stream_pcm: true`）的客户端生效：模型说出第一句，就开始合成播放，不等整段答完。MP3 客户端按协议要等 `final` 才播，所以仍是整段一次播放，行为不变。

### 工作原理

1. 网关调大脑时请求「分片」；启动器在请求里带 `stream_fragments`（开关在启动器侧读，子进程不继承产品环境变量）。
2. `chat_entry` 用 **同一次** 流式请求（`stream=True`）拿模型输出，每段文字写一行 `{"type":"fragment","text":...}`，最后一行仍是结果。中途断了就按"结果未知"处理，**绝不重发**。
3. 启动器（热引擎与冷启动两条路）严格解析分片行，交给网关回调。
4. 网关把分片喂进 `LiveReply`；凑出第一句后起 **一个** 播放任务，按顺序合成后续句子，整轮只有一个 `final`。答案定稿后只补播还没成句的尾巴。
5. PCM 流中途失败：等整段答案，改发一个完整 MP3（与原有回退一致），不会重复播放已经出声的部分之外的内容。

### 开关

```bash
JARVIS_STREAM_VOICE=off   # 回到等完整答案再播（写进语音网关 launchd plist 的 EnvironmentVariables）
```

### 与打断的关系

开口打断照常有效：新一轮 generation 让旧回调直接丢弃分片，播放任务被取消，不会串到下一轮。

### 日志

| 日志 | 含义 |
|---|---|
| `tts_first_chunk … ms=` | 首包耗时；边想边说时它早于 `turn_timing` |
| `turn_timing … brain_ms=` | 大脑整段答完的耗时 |
| `tts_timing … tts_mode=stream` | 一整轮只有一条（一个播放任务） |

## 八、语种识别

JARVIS 回复时要决定用英文 Piper 音色还是中文思思音色，取决于这句话是中文还是英文。
这件事由 `voice/voice_langid.py` 里的 `ShadowLanguageDetector` 负责。

### 原理

目前的规则（`voice_piper.detect_language`）按 CJK 字符密度判断：中文字符 ≥ max(2, 总字母数的 15%) 就判中文，否则看拉丁字母有没有，有就判英文，两者都没有默认中文。这个规则速度快、无外部依赖，但对短句或中英混杂文本有局限。

**fast-langdetect**（Facebook FastText lid.176 模型）是候选替代：对任意文本做 176 种语言识别，返回置信度分数。

### 工作模式

通过环境变量 `JARVIS_LANGID_MODE` 控制：

| 模式 | 行为 |
|---|---|
| `off` | 只用现有规则，候选从不调用；和上线前完全一致 |
| `shadow`（**默认**）| 规则决策，候选也运行但不影响声音；分歧记入 `learning.db` |
| `on` | 候选置信度 ≥ 0.5 时用候选，否则回退规则 |

`shadow` 模式下行为对外完全透明——用什么声音和之前完全一样，只是后台多了一份数据。

### 安装候选库

```bash
scripts/install_langid.sh
```

没有哈希时脚本拒绝安装。先在联网机器生成哈希，填入 `voice/requirements-langid.txt`，再安装。

### 评估与切换

当 `learning.db` 里 `language_id` 任务积累到 200 条以上并有 outcome 标注之后，在 `packaging/learning_eval.py` 的 `TASK_KINDS` 加一行：

```python
"language_id": "setfit",
```

再运行 `evaluate(root, "language_id")` 就能比较候选和规则的准确率。评估结果为 `better` 时，才考虑把 `JARVIS_LANGID_MODE` 改为 `on`。

### 日志

| 日志 | 含义 |
|---|---|
| `fast_langdetect_unavailable error_type=…` | 候选库没装，自动回退规则，只打一次 |
| `fast_langdetect_inference_error` | 单次推理异常，回退规则，只打一次 |
