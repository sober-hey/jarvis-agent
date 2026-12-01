# nanoMuse 与 GDDXX-Jarvis 借鉴调研（2026-10-23）

> 目的：对照 JARVIS 的已知缺口（见 `docs/reports/PRODUCTION_GAP_INVENTORY_20261021.md`），
> 从两个外部项目中找出可借鉴的设计与实现。**本轮只调研，不改产品代码。**

## 0. 调研对象、方法与证据等级

| 项目 | 版本 | 本地路径 | 许可 | 规模 |
|---|---|---|---|---|
| nanoMuse | v1.0.5（源码 zip，缺 2 个 Android 子模块，不影响阅读） | `优秀项目借鉴/nanoMuse-1.0.5/` | **GPL-3.0-or-later**（基于 OpenMinis） | Python 核心约 4.9 万行 + Kotlin/Swift/TS 三端 + relay；测试 645 个 |
| GDDXX-Jarvis | v0.3.0（源码 zip，完整） | `优秀项目借鉴/GDDXX-Jarvis-0.3.0/` | 主体 MIT；`vendor/grok-build` Apache-2.0 | Electron+Node 核心（api.js 2870 行等）+ 96 个 probe 脚本 |

- 证据等级：**静态源码阅读**（两名隔离子代理逐文件核对，所有结论带文件路径；未运行任何代码、未联网验证运行时行为）。公开背景（star 数、论文）来自网页搜索。
- 出处：nanoMuse 官方库 github.com/nano-muse/nanoMuse，论文 arXiv 2610.08699；GDDXX-Jarvis 来自 github.com/shitoudaidi/GDDXX-Jarvis Releases。
- 许可说明：nanoMuse 为 GPL-3.0。**2026-10-23 Sir 决定并已执行：本项目由 MIT 换证为 GPL-3.0-or-later**（主仓与 public-repo 的 LICENSE/README 均已更新；此前以 MIT 发布的历史版本仍受 MIT 约束）。换证后**可以直接借用 nanoMuse 的代码**（需保留其版权与来源声明）。GDDXX-Jarvis 主体 MIT 可直接参考实现；其 Piper「Jarvis」音色模型版权不明（详见 §4.5，Sir 已知悉风险并需要此音色，推荐走 FX 链移植路线规避）。

## 1. 两个项目一句话定位

- **nanoMuse**：与我们定位几乎重合的「跨设备常驻个人智能体」（手机上真的跑完整 agent），工程成熟度高；最值钱的是 **Sentinel 审批边界、失败分类与常驻韧性、凭据隔离、运维脚本**。弱点：四套原生实现并行（我们明确不学）、运行时无自动模型切换、无 exactly-once。
- **GDDXX-Jarvis**：Windows 单机「科幻控制室」语音助手，来源是对某 Jarvis 式内核的二次开发；最值钱的是 **LLM 调用韧性、语音打断（barge-in）全参数集、turn-trace 调试器、probe 合同测试体系、云 ASR 代理细节（含百炼/火山实现）**。弱点：语音回答强制英文、无跨供应商切换、巨石文件。

## 2. 对照 JARVIS 缺口的逐项映射

> 缺口编号沿用 `PRODUCTION_GAP_INVENTORY_20261021.md`。"n:" = nanoMuse 证据，"g:" = GDDXX 证据。

### A1 模型断供导致常驻停摆（我们曾因 402 停摆、无 24h 通过）
- n: **失败分类层** `nanomuse/server/failures.py`——所有模型/网络异常映射为稳定 code + 一句「接下来怎么办」；worker 全捕获后把 agent 拨回 IDLE，**轮失败不杀常驻**（`server/service.py` L1278-1292）；调度器吞异常 30s 后继续。
- g: **调用韧性四件套**（`src/core/llm.js`）：流空闲 45s 超时判死、退避重试 [800,2500]ms 且「已流出内容不重试」、429 单独降速 10 分钟并消息重排队≤3 次、90s watchdog 强杀卡轮、**草稿挽救**（已生成的回答用独立 30s signal 兜底投递，绝不蒸发）。
- 两家都没有 24h 长稳测试证据。**结论：A1 的解法不是「保证不断供」，而是「断供只废一轮、常驻活着、用户被告知出路」。**

### A2 无自动模型故障切换
- n: 运行时侧没有；**手机端有完整 ModelGroup**（`ios/Providers/ModelGroup.swift`、`ModelGroupRouter.swift`）：fallback/loadBalance 双策略、limited/always 两档触发、候选环绕一圈、sticky cursor、重试倒计时可视化。**设计完整，应移植到我们网关/守护进程层（服务端比客户端更对）。**
- g: 无跨供应商切换（仅 MiMo 有模型列表降级）；另有 60s 滑窗 RPM/TPM 配额追踪、>95% 跳过本轮（`quota.js`）。

### A5 取消/崩溃副作用安全
- n: 没有 exactly-once（诚实短板），但有三件实用缓解：取消在「步间」生效；重启后 `_repair_dangling_tool_calls` 给孤儿 tool call 补占位结果（否则供应商拒收历史）；**带 warning 的危险调用永远只授一次权，不进长期授权**。
- g: 无系统性方案。
- **结论：exactly-once 仍要靠我们自己的 K 系内核；可先抄「转录缝合三件套」止血。**

### A7/D4/D6 手机/手表语音闭环、流式 TTS、打断
- n(iOS，是我们客户端的最佳蓝本)：Silero VAD v5+WebRTC APM 分段（`ios/Providers/Voice/VoiceActivityDetector.swift`）；**有序流式 TTS 队列 + 动态批窗**（实测 secPerChar/合成延迟，推算下一批最少字符数，首批尽快发；`VoiceOutputPlayer.swift`）；token 流「段落优先、句子兜底」切批喂 TTS（`AIChatViewModel.swift::feedDynamicTTS`）；TTS 供应商 sticky failover；iOS 后台靠「定位心跳+后台音频」两条腿续命并分档显示（`BackgroundKeepAliveManager.swift`）。
- g(软件 AEC 场景的打断参数集)：**两阶段 duck barge-in**——TTS 开播 600ms 不检测→学习回声基线→3 帧超阈先压低音量→duck 内再 10 帧确认人声才真打断，冲击噪音自动恢复；**三层音频缓冲不丢字**（重连缓冲 8s、TTS 期 1.5s 预缓冲回放、interim 提级）；识别停滞 3.5s 看门狗自愈重连（`src/ui/voice/voice-core.js`、`voice-continuous.js`）。
- g 另有**云 ASR 后端代理**（`src/core/voice/cloud-asr.js`）：百炼 Paraformer 的 seg 去重/task-finished 自愈、火山豆包流式 ASR 二进制帧实现——与我们的百炼 ASR/火山 TTS 技术栈直接对口。
- g 唤醒词方案：无 KWS 引擎，「RMS 门控懒启动 ASR + 同音字表模糊匹配」（`src/ui/voice/wake-phrase.js`），有 probe 回归；成本极低，可作我们 iPhone 删掉唤醒词后的替代思路参考。

### B1/B4 工具/技能自主执行闭环
- n: think→Sentinel→act 循环 + 卡死检测（连续 3 条相同签名注入换路提示）+ max_steps 强制收尾（`agent/core.py::run`）；**四级 ladder**（skill/CLI→带登录态 fetch→内置浏览器→屏幕操作），且审计日志记 channel 让 ladder **可度量**；skills 用 Agent Skills 标准格式，模型只见索引按需加载；MCP 工具可**逐工具覆写风险等级**（`config.py::MCPToolPolicy`）。
- g: **行为护栏包**（`llm.js`）：熔断三规则+「汇报通道豁免熔断」防死锁、18 步不确定检查点、slow-ack 先应一声、伪调用/假记忆/漏发检测、只读工具自动并行；**ACP 外挂执行器**——约 400 行 JSON-RPC stdio 客户端把现成 coding agent（grok CLI）挂为「工程手」，权限请求透传 UI 审批（`src/core/grok-build.js`）。弱点：路由靠前端正则，主模型不能主动委派。

### B7 统一可追溯记忆账
- n: 单 SQLite + `memory_log` 全变更**可撤销**；记忆整理（tidy）带防幻觉护栏——**合并句不得出现任何源记忆没有的词**（`memory/consolidate.py::_no_new_words`）；CJK bigram 关键词检索 + 可选 embedding 融合、失败全程降级。手机端是「策展 Markdown（SOUL/USER/GLOBAL.md）+ 每日日记账」双层明文记忆，用户可直接编辑。
- g: FTS5 全文 + embedding 双路召回、`recall_audit` 召回可观测表、线索(threads)+承诺(commitments)模型；但整体过度复杂、无量化评测，只宜单点借鉴。

### B9 边想边说
- n: 服务端 token 流有 `<think>` 跨 delta 过滤器（`llm/base.py::ThinkStreamFilter`）；客户端见 A7 的动态批窗。**服务端→TTS 的完整链路它也没有（实时语音因成本被砍）。**
- g: token 流是真流式（think/text 双路），但 React UI 仍等全文完成才整段 TTS；它的替代策略是**砍延迟**：语音轮撤掉 send_message 工具省一轮调用、温度压 0.35、慢工具先应一声。
- **结论：B9 两家都没完整做成；最佳拼法 = 我们网关已有的 TTS 流 + n 的客户端动态批窗 + g 的「省一轮调用」。**

### C2 急消息打断当前思考
- n: 软打断——`inbox` 在**每次模型调用间隙** drain 折叠进上下文并重建 system prompt（`agent/core.py` L104-119、L432-436，约 20 行逻辑）；硬打断只有整轮 cancel。
- g: **双层优先级队列 + 抢占 abort**（`queue.js` 126 行 + `shouldPreemptFor`）：user 永远先于 background、高优先级直接 `abort()` 当前轮、半成品「微信式丢弃」靠对话窗续上、同人同渠道旧消息被新消息吞并。**比我们现在「等检查点」的模型更激进，参考价值高。**

### E1 凭据隔离（key 仍进模型子进程）
- n: **三层隔离**可整体移植为设计——vault 占位符 `{{vault:NAME}}` 只给 `accepts_secrets` 白名单工具解析，shell/python 拒收；子进程 `scrubbed_env` 剥除一切凭据类环境变量；全部工具输出反向 `redact()`；Linux 下 bubblewrap 沙箱使 home 目录在箱内不存在（`vault/vault.py`、`tools/shell.py` L40-53、`sandbox.py`）。
- g: 聊天内粘贴 key 自动识别/验证/入库后**物理删除该条消息**（`key-auto-config.js`）；公开错误脱敏有专门 probe。

### E2 网关认证/TLS/设备令牌
- n: Bearer token（0600 文件）+ **禁 URL 携带 token**（会进 access log，返回 401 并教正确姿势）+ 媒体用签名短时 ticket；云侧每设备一把 key（只存 hash）、会话逐个吊销、全局登出立即断 socket；本地同样无 TLS（TLS 在 relay 的 Caddy 层终结）。
- g: loopback 信任 + 写操作要求 Bearer、WS 校验 Origin、按 IP 滑窗限流、请求体上限；**读接口 loopback 无鉴权是它的信任边界，我们别学**。

### E5/E6 备份、监控告警、日志轮转
- n: **可直接改写复用的运维脚本对**（逻辑简单建议重写避开 GPL）——`cloud/deploy/nanomuse-hk/backup.sh`：SQLite online-backup 每日 systemd timer、gzip 保 30 天、连 .env 一起备；`selfcheck.sh`：10 分钟自检（健康/磁盘/**最新备份年龄>48h 报警**）+ webhook 告警每小时去重。日志 loguru 10MB×5 轮转。
- g: 无（单机产品）。

### 多设备同步/仲裁
- n: relay 协议规格完整（`docs/hub.md` 可直接当 spec 读）：每设备一条 outbound WS、`@Mac` 提及路由、**审批回流发起设备**、全账号单主会话（cid_main adopt + mid 去重）、presence；无 relay 时各设备独立完整工作。凭据永不过 relay（connectors 目录只同步元数据，带 secret 字段直接拒收）。
- 它没有我们的「设备让路仲裁」；GUI 冲突用「最近连接者胜」。两套思路可互补。

### A3/A4 Mac→Linux 迁移
- n: 平台差异全部显式化——bwrap 仅 Linux、Wayland 明确拒绝并说明原因、打包 Python 的 TLS 信任根修补（`certs.py`，我们迁 Linux 会踩同一坑）、Docker 非 root + cap_drop ALL、`self-host.sh` 一条命令自托管。
- g: Electron+嵌入式 Python+本地模型的 Windows 打包管线完整（asarUnpack、便携 Python、模型资产校验、sha256 sidecar、tag-版本五处强校验），对我们发布工程有参考价值。

## 3. 合并后的可借鉴清单（按 解决痛点价值 × 实现成本 排序）

| # | 借鉴点 | 解决缺口 | 来源与证据 | 预估成本 |
|---|---|---|---|---|
| 1 | 失败分类层 + 轮级隔离（断供只废一轮不杀常驻，结构化告知出路） | A1 | n:`server/failures.py`、`service.py` worker | 0.5-1 天 |
| 2 | LLM 调用韧性：流空闲超时/已流出不重试/429 降速重排队/watchdog/草稿挽救 | A1 | g:`llm.js`、`index.js` | 1-2 天 |
| 3 | 转录缝合三件套：取消补占位、重启修孤儿 tool call、危险调用永不长期授权 | A5 | n:`service.py`、`agent/core.py` | 1 天 |
| 4 | ModelGroup 故障切换路由器（放我们服务端） | A2 | n:iOS `ModelGroupRouter.swift` 设计 | 2-3 天 |
| 5 | 双层优先级队列 + 抢占 abort + inbox 折叠软打断 | C2 | g:`queue.js`；n:`agent/core.py` | 1-2 天 |
| 6 | Turn-trace 取证器（每轮模型实际所见上下文可回放） | 调试基建/C7 类对账 | g:`runtime/turn-trace.js`+`turn-trace.html` | 1 天 |
| 7 | 流式 TTS 动态批窗 + 有序预取队列 + sticky TTS failover（客户端） | A7/D4/B9 | n:iOS `VoiceOutputPlayer.swift`、`feedDynamicTTS` | 3-5 天 |
| 8 | Barge-in 两阶段 duck + 三层音频缓冲 + 识别停滞看门狗 | D4/C2 | g:`voice-core.js`、`voice-continuous.js` | 3-5 天 |
| 9 | 凭据三层隔离：vault 占位符 + accepts_secrets 白名单 + scrubbed_env + 输出 redact | E1 | n:`vault.py`、`shell.py`、`gate.py` | 2 天 |
| 10 | Sentinel 决策顺序 + `tool:target` 能力授权（once/conversation/session/24h/always）+ taint 出网必问 | A5/C4/E 边界 | n:`policy.py`+`grants.py`+`gate.py`（约 800 行，可整体移植设计） | 1 周 |
| 11 | 备份+自检脚本对（SQLite online-backup、备份年龄报警、webhook 去重） | E5/E6 | n:`cloud/deploy/nanomuse-hk/`（重写避 GPL） | 1 天 |
| 12 | 云 ASR 代理细节：百炼 seg 去重/自愈重连、RMS 门控懒启动、本地降级路由 | A7/D6 | g:`cloud-asr.js`、`api.js` | 2 天 |
| 13 | 审计台账带 channel + ladder 可度量；relay ledger 记 tokens/成本/request_id | B7/额度监控 | n:`sentinel/audit.py`、`cloud/db.py` | 2 天 |
| 14 | Probe 合同测试体系（真实运行时端到端断言：延迟窗口、凭证安全、发布完整性） | D2/发布工程 | g:`scripts/probe-*.cjs`、`electron/main.cjs` E2E | 持续投入 |
| 15 | next_wake_at + 宿主闹钟协议（调度器广播最早到期时刻，手机设 exact alarm 回打 /wake） | 常驻心跳/省电 | n:`service.py` L1529+ | 1-2 天 |
| 16 | 记忆整理防幻觉护栏（合并句不得出现源记忆没有的词）+ memory_log 可撤销 | B7/A6 | n:`memory/consolidate.py`、`store.py` | 1-2 天 |
| 17 | ACP 外挂执行器（把成熟 coding agent 挂为「工程手」，权限透传审批） | B1/B4 | g:`grok-build.js`（改进：做成模型可调用的工具） | 1 周 |
| 18 | 聊天内粘贴 key 自动配置并物理删除原消息 | E1 体验 | g:`key-auto-config.js` | 0.5 天 |

## 4. 明确不学的

1. nanoMuse 的**四套原生实现**同一产品（parity 文档的存在就是症状；运行时与手机端能力割裂即为后果）。
2. GDDXX 的**本地唯一英文音色**导致语音强制英文；PyTorch 版 whisper tiny + 嵌入式 Python 的本地 ASR 选型（该用 sherpa-onnx/faster-whisper 一类）。
3. GDDXX 的前端正则路由工程任务、`tts-fx.js` 里的「时间密码付费墙」、GET 读接口 loopback 免鉴权。
4. 两家共同的坑：无 24h 长稳证据、无 exactly-once——**这两项仍是我们自己的 K 系内核要啃的，外部无现成答案**。
5. 任何 nanoMuse 代码的直接复制（GPL 传染）；GDDXX 的 Jarvis 音色模型（版权不明）。

## 4.5 专题：GDDXX「贾维斯音色」技术栈拆解（2026-10-23 补充，Sir 点名需要）

**音色 = 一个英文 Piper 模型 + 两层「金属化」后处理**，三者可拆开用：

1. **基底模型**：Piper TTS（VITS 架构、ONNX、CPU 可跑、`piper-tts>=1.3.0`），模型 `jarvis-high.onnx`（157MB，en_GB 英音 RP，22050Hz 单说话人，音素器 espeak-ng）。
   下载源是 modelscope `rubintry/jarvis`（`scripts/install-jarvis-voice.ps1`），目录结构 `en/en_GB/jarvis/high/` 与 HuggingFace **`jgkawell/jarvis`** 完全一致——即 modelscope 包是 HF 社区模型的转存。该音色是社区训练的"贾维斯"克隆（训练数据未公开，普遍认为仿漫威电影 Paul Bettany 配音；另有 `gstratto75/Jarvis_Real` 明确自称用 Paul Bettany 原声训练）。**版权/声音权属不明：自用低风险，商用/分发风险自担；且模型只会英文，无法说中文**——GDDXX 为此付出"语音强制英文+屏显中文翻译"的产品代价。
2. **服务端 FFmpeg 金属滤镜链**（`src/core/voice/jarvis_tts.py` L44-48，合成后整段处理）：
   `aecho=0.8:0.85:20|45|70:0.45|0.32|0.12`（3 抽头短回声）→ `chorus=0.4:0.6:45:0.2:0.18:1.2` → `bass=g=4:f=110` → `treble=g=2.5` → `highpass=f=90` → `lowpass=f=8500`，再做峰值归一（TARGET_PEAK 0.97/增益 1.5）；语速 length_scale=1.05。
3. **客户端 Web Audio 实时效果链**（`src/ui/audio/tts-fx.js`，465 行，参数全带注释，**可叠加在任何 TTS 音色上**）：
   高通 110Hz → 低通 7200Hz（通信底色）→ presence 峰值 3kHz/+6dB/Q1.2（金属脆感）→ 并联五支路：干声 0.8、代码合成 IR 卷积混响（0.5s 尾/预延时 15ms）、合唱失谐（22ms±3ms @0.35Hz）、**金属梳状/Flanger（6ms 短延时+反馈 0.6=金属共振命门，LFO 0.2Hz 扫动）**、waveshaper 失真（drive 0.4/mix 0.03）、**环形调制 150Hz/mix 0.4（机器人签名音）** → 限幅器（-3dB/20:1）+ tanh 软削波防爆音；20ms 淡入消咔哒；任何一步失败退回原生播放绝不变哑。

**对我们的三条路线**（詹 D5/D6 音色需求）：
- **路线 A（推荐，1-2 天）**：保留火山 seed-tts-2.0 中文音色，把第 2/3 层「金属化处理」移植过来——网关侧用 FFmpeg 滤镜链（我们已依赖 ffmpeg），或客户端实时做（Web 面板用 Web Audio 直接改 tts-fx.js——MIT 许可可直接拿；iOS/Watch 用 AVAudioEngine 等效节点：AVAudioUnitEQ/Delay/Distortion/Reverb）。**中文版贾维斯质感，零模型风险**。
- **路线 B（0.5 天，顺手）**：Piper + jarvis-high 作为**英文场景/断网兜底**本地 TTS（Mac/Linux CPU 可跑），兼解云 TTS 故障时的降级链路；仅限英文内容。
- **路线 C（重，另立项）**：训练中文"贾维斯风"音色（火山声音复刻或开源 CosyVoice/GPT-SoVITS 克隆）——训练数据用电影原声则版权风险与路线 B 相同，成本高，暂不建议。
- 不搬：tts-fx.js 里的「付费密码解锁门」（L105-143）。

## 5. 不确定事项

- 两库均未实际运行；延迟/稳定性数字只来自其源码注释与 probe 断言窗口。
- GDDXX 文内出现的「DeepSeek V4 Pro」「SpaceXAI」等表述与公开世界线不符，按源码原文记录，未外部核实；`@xai-official/grok` npm 包真实性未核实。
- nanoMuse Android Kotlin 端 ModelGroup 运行时路由细节未逐行核（配置结构已确认存在）。

## 6. 下一步建议（待 Sir 决策，本轮不动手）

1. 若只挑三件先做：**#1 失败分类层（A1）→ #5 抢占队列（C2）→ #10 Sentinel 授权模型（A5/C4）**——分别对应最疼的停摆、打断、安全边界。
2. 语音方向挑两件：**#7 动态批窗（iPhone/Watch）+ #8 barge-in duck（网关/客户端）**，与现有火山 TTS 流式网关正好拼成完整链路。
3. `优秀项目借鉴/` 目录需按仓库规矩处理：加入 `.gitignore`（247MB 外部代码不应进 git）并在 `INDEX.md` 登记——待允许修改时执行。
