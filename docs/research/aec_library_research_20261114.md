# 回声消除（AEC）选型研究：成熟库与成熟方案

日期：2026-11-14 ｜ 目的：P0.6 设备音频栈的 AEC 用哪一层、用谁的 ｜ 结论：**有成熟库，但都在 C++/Swift 层，Python 没有可用于生产的实时 AEC**；JARVIS 首选 Apple 系统级 voice processing，不达标再上 WebRTC AEC3，最后才考虑买 Krisp。

---

## 一、先给结论（一张表）

| 方案 | 类型 | 许可 | 平台 | 成熟度 | 集成成本 | 建议 |
|---|---|---|---|---|---|---|
| **Apple Voice Processing（AUVoiceIO / AVAudioEngine voice processing）** | 系统 API | 随系统 | macOS 10.15+ / iOS 13+ | ★★★★★（FaceTime 同款） | 2–3 人日 | **首选** |
| **WebRTC AEC3**（`webrtc-audio-processing` 2.x / LiveKitWebRTC） | 开源库 | BSD-3 / MIT 包装 | 全平台 | ★★★★★（Meet/Zoom/Teams 同源） | 5–8 人日 | 备选/叠加 |
| **Krisp Audio SDK** | 商业 SDK | 商业授权 | Mac/Win/Linux/Android/iOS | ★★★★★（Discord/Twilio/RingCentral 在用） | 3–5 人日 + 询价 | 买时间时用 |
| **SpeexDSP AEC** | 开源库 | BSD-3 | 全平台 | ★★☆☆☆（MDF，无延迟对齐/无 NLP） | 1–2 人日 | 只做离线对拍/兜底 |
| **DTLN-aec** | 开源模型 | MIT | TF-Lite，全平台 | ★★★☆☆（AEC Challenge 2021 第 3 名） | 2–3 人日 | 叠在 AEC 后做残余抑制 |
| **Python 绑定（PyPI）** | 绑定 | — | — | ★☆☆☆☆（2016 年旧版 APM / Speex 0.1.1） | 0 | **不进生产**，只离线验证 |

---

## 二、逐项细节

### 1. Apple Voice Processing（首选）

**是什么**：Apple 的语音处理音频单元（`kAudioUnitSubType_VoiceProcessingIO`，AVAudioEngine 里就是 voice processing mode），内置 AEC + NS + AGC，FaceTime/Phone 用的就是它。WWDC19 原话：“AVAudioEngine now has a voice processing mode. The main use case for the mode is echo cancellation and voice-over IP applications.”

**怎么开**
- macOS：`AVAudioEngine.inputNode.setVoiceProcessingEnabled(true)`（macOS 10.15+；同时把 output node 也打开，保证参考信号走同一音频图）。
- iOS：`AVAudioSession` 设 `.playAndRecord` + `.voiceChat` 模式，`setPrefersEchoCancelledInput(true)`；先查 `isEchoCancelledInputAvailable`，读 `isEchoCancelledInputEnabled` 确认生效。
- 关键前提：**MOSS 下行的 PCM 必须用同一个 AVAudioEngine 的 player node 播放**，AEC 才拿得到参考；用 `afplay` 或独立 AudioQueue 播，AEC 没有参考信号，等于没开。

**四个已知坑（都有公开案例）**
1. **启动不收敛**：刚开播的前几百毫秒，AEC 还没对齐，问候语会被录进去（Apple 论坛有专门 thread）。→ 开麦前先空播 300–500 ms 静音预热。
2. **格式/声道被改**：开启后输入声道可能从 1 变 2、采样率被改（开发者论坛/StackOverflow 多例）。→ 用 `inputNode.outputFormat(forBus:0)` 动态取格式，不要写死。
3. **音量变小**：有报告开启后输出音量下降，需要补偿增益（注意别把回声也放大）。→ 做一次响度标定。
4. **路由切换失效**：外放↔耳机↔蓝牙一变，回声路径全变。→ 路由变化时停播 300 ms、重建音频图。
5. **CPU**：社区实测约占单核 12%（不用约 0.6%）——比想象中贵，但可接受；iPhone 上要实测电量。

**为什么首选**：零依赖、不增包体、系统维护、硬件优化，且**我们本来就在 Apple 平台上**。

### 2. WebRTC AEC3（工业标准备选）

**是什么**：libwebrtc 的 Audio Processing Module，AEC3 是当前主流（10 ms 帧、内置延迟估计、双讲检测、非线性残余抑制）。Google Meet、Zoom、Teams 类产品同源。

**两种拿法**
- **`webrtc-audio-processing` 2.x**（PulseAudio 维护，BSD-3，代码基线 WebRTC M131）：C++ 库，meson 构建，可编 macOS/iOS/arm64；带 AEC3/NS/AGC/VAD。
- **`LiveKitWebRTC` xcframework**（MIT 包装，iOS 13+/macOS 10.15+，SPM 直接引）：整包 WebRTC，体积大（几十 MB），但接入最省事；若以后设备↔网关改走 WebRTC，这套直接复用。

**优点**：质量业界最好之一；不依赖系统（将来上 Windows/Android 同一套）。
**代价**：包体、C++/构建链、需要把 far-end 参考和 mic 严格对齐（10 ms 帧），调试成本高；强非线性失真（小喇叭大音量）仍需残余抑制。

### 3. Krisp Audio SDK（商业）

C/C++ 库，Mac/Win/Linux/Android/iOS 全支持；官方称 200M+ 设备在用（Discord、RingCentral、Twilio）。AEC + 降噪一起给，按设备/年授权，要询价。
**适合**：不想自己调 AEC、预算允许、要最快上线。**风险**：年费 + 供应商锁定；离线/内网场景要确认授权模式。

### 4. SpeexDSP（便宜但弱）

`libspeexdsp` 的 `speex_echo_cancellation`：MDF 自适应滤波，**没有延迟对齐、没有 NLP（非线性处理）**，双讲时容易把远端（JARVIS 的声音）消过头或消不干净。PyPI 有 `speexdsp` 0.1.1 绑定（SWIG）。
**用途**：服务端离线对拍、生成测试基线；**不进生产**。

### 5. DTLN-aec（神经残余抑制）

MIT；TF-Lite；三档 1.8M / 3.9M / 10.4M 参数；AEC Challenge 2021 第 3 名。块处理，算法延迟几十毫秒。
**正确定位**：不是替代 AEC，而是**叠在线性 AEC 之后**吃掉残余回声（业界叫 residual echo suppression）。Apple AEC3 之后再挂它，能明显改善“大音量外放”这一格。

### 6. 关于 Python 生态（重要）

PyPI 上的 `webrtc-audio-processing` 0.1.3 是 2016 年的旧绑定（APM 老版本，示例只有 VAD/NS/AGC），`speexdsp` 0.1.1 也是老库。**没有任何一个可以直接拿来做实时、低延迟、生产级 AEC**。
→ 结论：AEC 必须在设备端（Swift/C++）做；Python 只用于离线验收脚本（读 wav、算 ERLE）。

---

## 三、成熟方案（不只是库）

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 系统 AEC**（推荐首发） | Mac/iOS 用 Apple voice processing，播放走同一 engine | 零依赖、最快、FaceTime 同款 | 受系统实现限制，参数不可调；蓝牙/路由坑 |
| **B. WebRTC 传输层** | 设备↔网关从裸 WebSocket 换成 WebRTC（LiveKit/Pion/Janus），AEC/NS/AGC/抖动缓冲/丢包补偿一次到位 | 长期最优，多设备/弱网都受益 | 换传输层，网关要媒体服务；工作量最大（+10–15 人日） |
| **C. 商业 SDK** | 集成 Krisp C 库 | 质量稳、上线快 | 年费、锁定 |
| **D. 自建 AEC3 + DTLN** | `webrtc-audio-processing` + DTLN-aec 残余抑制 | 完全可控、可调 | 最费工（+10 人日以上），要调参 |

**行业事实**：LiveKit 官方文档写得很直白——“WebRTC cancellation runs in the client only”；它的云端提供的是 Krisp/ai-coustics 的**降噪**，不是回声消除。也就是说：**没有一家把 AEC 放在云上**，这跟我们的判断一致。

---

## 四、给 JARVIS 的路线（建议）

1. **P0.6 第一版**：Mac 用 `AVAudioEngine` voice processing（`setVoiceProcessingEnabled(true)`），iPhone 用 `.voiceChat` + `setPrefersEchoCancelledInput(true)`；MOSS 下行 PCM 走同一 engine 的 player node。**先做这一版，2–3 人日。**
2. **测**：ERLE、自打断率、双讲失真、启动收敛时间、CPU。矩阵：AEC 开/关 × 外放/耳机 × 音量 × 距离 × 环境。
3. **不达标**（比如外放 2 米 ERLE < 15 dB）：叠加 **LiveKitWebRTC 的 AEC3**（先用它的 `RTCAudioSession`/APM 单独跑，不必换传输）；预计 3–5 人日。
4. **还不够**：叠 **DTLN-aec** 做残余抑制（2–3 人日，TF-Lite 直接跑）。
5. **仍不行 / 要最快上线**：询价 **Krisp**，3–5 人日集成。
6. **长期**（P3 之后）：评估方案 B——设备↔网关改 WebRTC，把 AEC、弱网、多设备一次解决。

**不建议**：用 SpeexDSP 上生产；用 Python 做实时 AEC；把 AEC 放服务端（拿不到参考信号，除非把播放音频回传，带宽和时钟都对不上）。

---

## 五、验收方法（可复算）

| 指标 | 怎么算 | 门槛 |
|---|---|---|
| ERLE | `10·log10(E[mic²] / E[residual²])`，播已知语音、麦克风录回，AEC 前后对比 | ≥ 15 dB（外放 2 m） |
| 自打断率 | MOSS `input.transcript` 里出现自己刚说的话 / 100 轮 | 0 |
| 双讲失真 | 用户说话时 JARVIS 同时播报，比较 AEC 前后用户语音的 PESQ（或人工听测 10 条） | 不明显发闷/断续 |
| 启动收敛 | 开播后多久 AEC 生效 | ≤ 500 ms（预热补） |
| CPU | Instruments / `powermetrics`，单核占比 | ≤ 15%（Mac） |
| 路由切换 | 外放↔耳机切换后 1 秒内是否恢复 | 无自打断 |

仿真可先用 `pyroomacoustics` 生成房间冲激响应做回归；**最终以真机录音为准**。

---

## 六、工时汇总（相对 P0.6）

| 项 | 人日 |
|---|---|
| Apple 系统 AEC 接入 + 预热/格式/路由处理 | 2–3 |
| 测试矩阵与 ERLE 工具 | 1–2 |
| （备选）LiveKitWebRTC AEC3 集成 | 3–5 |
| （备选）DTLN-aec 残余抑制 | 2–3 |
| （备选）Krisp 集成 | 3–5 + 授权费 |

P0.6 预算从 4–5 人日调整为 **5–7 人日**（含测试工具）。
