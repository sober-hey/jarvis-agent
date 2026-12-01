# 可选组件清单（不随公开仓库分发的能力）

> 依据：`docs/planning/CAPABILITY_ABSORPTION_PRINCIPLES.md` 第 3 节。凡因许可、体积或隐私不随公开仓库分发的模型、音色或第三方工具，都登记在这里。
> 每新增一项必须写清：缺失时会怎样、从哪下载、装到哪里、怎么装、怎么验收、许可限制。
> 没装这些组件时，JARVIS 照常运行，只是对应能力降级（见各条「缺失时」）。

## 总览

| 组件 | 提供的能力 | 缺失时 | 安装方式 | 许可 / 掌控度 |
|---|---|---|---|---|
| Piper 英文贾维斯音色 | 用英文交流时用贾维斯声音说话 | 英文也用中文语音（思思）朗读 | `scripts/install_piper_voice.sh` | 引擎 piper-tts：GPL-3.0 ✅；音色模型：社区训练的克隆音，来源与版权不明 ⚠️，**仅限个人使用** |
| 本地 SenseVoice 识别模型 | 云端识别失败/超时兜底；可选补充情绪与声音事件；离线生活录音转写 | 兜底/情绪补充静默关闭（云端失败照旧报错，跟没装一样）；离线转写不可用 | `scripts/install_sensevoice.sh` | 引擎 sherpa-onnx：Apache-2.0 ✅；模型：FunASR/SenseVoiceSmall 许可，待核实 ⚠️ |
| CAM++ 声纹模型 | 识别是不是 Sir 在说话 | 不做声纹判断 | 见下文 | 待核实 |

---

## 1. Piper 英文贾维斯音色

- **能力**：回复是英文时，语音网关用 Piper 合成贾维斯声音；中文回复仍用火山「爽快思思」。
- **缺失时**：网关启动日志为 `english_voice engine=piper status=missing reason=…`，英文回复改用思思朗读，不会没声音。
- **下载来源**：
  - 首选 ModelScope：`https://modelscope.cn/datasets/rubintry/jarvis/resolve/master/jarvis%E8%AF%AD%E9%9F%B3%E6%A8%A1%E5%9E%8B/jarvis.zip`（压缩包内含 `jarvis-high.onnx` 与 `jarvis-high.onnx.json`）
  - 备用 Hugging Face：`https://huggingface.co/jgkawell/jarvis/resolve/main/en/en_GB/jarvis/high/jarvis-high.onnx`（及同名 `.onnx.json`）
  - 文件约 157 MB；安装脚本会打印两个文件的 sha256，首次安装后请把数值记录到本节，供以后核对。
- **装到哪里**：
  - 运行环境：`~/.jarvis/piper-venv`（独立 Python 3.12 环境，不进项目 `.venv`，避免被 `uv sync` 删除）；可用 `JARVIS_PIPER_VENV` / `JARVIS_PIPER_PYTHON` 改路径。
  - 模型：`~/.jarvis/models/piper/jarvis-high.onnx` 与 `.onnx.json`，目录权限 0700；可用 `JARVIS_PIPER_MODEL` 改路径。
  - 配置：`voice/voice_config.json` 的 `english_voice` 段。
- **怎么装**：在仓库根目录运行 `scripts/install_piper_voice.sh`（需要已安装 `uv` 与 `ffmpeg`，脚本可重复运行）。
- **怎么验收**：
  1. 安装脚本最后的自检会合成 "Good evening, Sir." 并打印时长，没有报错即可。
  2. `scripts/install_piper_voice.sh --sample ~/Desktop/jarvis-en.mp3` 生成试听文件，人工试听。
  3. 重启语音网关后，日志应出现 `english_voice engine=piper status=ready`；`gateway-status.json` 中 `english_voice_ready` 为 `true`。
  4. 用英文对 JARVIS 说一句话，应以贾维斯声音回答；改说中文，应切回思思。
- **许可**：Piper 引擎 GPL-3.0，可完全掌控；音色模型来源不明，**不得再分发或商用**，不得提交进本仓库。

## 2. 本地 SenseVoice 识别模型

- **能力**：两个用途，共用同一个模型/同一个常驐 worker 进程（`voice/sensevoice_worker.py`，由
  `voice/voice_sensevoice.py` 管理）：
  1. **云端识别兜底**：语音网关的云端识别（百炼 `qwen3-asr-flash`）失败、超时（默认 8 秒，
     `voice_config.json` 的 `asr_fallback_timeout_seconds` 可改）或报错时，改用本地 SenseVoice
     识别同一段音频，而不是直接报错。
  2. **情绪 / 声音事件补充（可选，默认关）**：SenseVoice 自带情绪标签（HAPPY/SAD/ANGRY/…）
     与声音事件标签（Laughter/Applause/BGM/…）。`asr_affect: "sensevoice"` 开启时，即使云端识别
     成功，也并行跑一次本地模型，只借用它的情绪/事件标签补进结果，绝不用本地文字替换云端文字。
  3. 离线生活录音转写（`voice/voice.py` 的 `LifelogASR`，走独立的 lifelog 目录/helpers，与上面两条
     不共用进程）继续按原样工作，不受这次改动影响。
- **缺失时**：`asr_fallback`/`asr_affect` 两条能力都静默关闭——云端识别失败照旧直接报错，
  跟没有这个模块时完全一样；网关启动日志记一条 `asr_fallback engine=sensevoice status=missing
  reason=model_missing|tokens_missing|import_failed`。`LifelogASR` 離线转写也缺失（不受影响，
  本来就是两件事）。
- **开关**：`voice/voice_config.json` 新键：
  - `asr_fallback`：`"sensevoice"`（默认，模型在就启用）/ `"none"`（禁用兜底，云端失败照旧报错）。
  - `asr_affect`：`"sensevoice"`（并行补情绪/事件，默认关）/ `"off"`（默认）。CPU 成本见下方「性能」。
  - `asr_fallback_timeout_seconds`：云端识别等待多久才转本地，默认 `8`（1–60 之间）。
  - `asr_model_dir` / 环境变量 `JARVIS_SENSEVOICE_MODEL_DIR`：模型目录，默认见下。
- **下载来源**：k2-fsa/sherpa-onnx 官方 GitHub Release（`asr-models` 标签），int8 量化版，
  从 `https://www.modelscope.cn/models/iic/SenseVoiceSmall` 导出：
  `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2`
- **装到哪里**：`~/.jarvis/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/`
  （含 `model.int8.onnx`、`tokens.txt`），目录权限 0700，文件权限 0600。
- **怎么装**：在仓库根目录运行 `scripts/install_sensevoice.sh`（需要 `uv`、`curl`、`tar`；可重复
  运行）。与 Piper 不同，`sherpa-onnx` 不需要独立 venv——它已经是 `pyproject.toml` 的 `runtime`
  extra 里的常规依赖（`voice/voice_speaker.py` 的 CAM++ 声纹模型已经在用同一个包），脚本只会
  `uv sync --extra runtime` 装进主 `.venv`。
- **Linux 服务器可行性（阿里云 ECS，无显卡，x86_64 CPU）**：`sherpa-onnx` 在 PyPI 上发布了
  `manylinux2014_x86_64` 的 cp312 wheel（`uv.lock` 里已锁定），纯 CPU 可跑，不需要 GPU/CUDA；
  int8 量化模型体积和算力都适合常驻在轻量 ECS 上（符合
  `docs/planning/CAPABILITY_ABSORPTION_PRINCIPLES.md` 4.5 节「服务器只放能在普通 CPU 上跑的小
  模型（如语音识别兜底）」的设计约束）。macOS 上用的是同一个 wheel 系列的 macOS 版本，行为一致。
- **怎么验收**：
  1. 安装脚本最后的自检会起一次真实的 `sensevoice_worker.py` 子进程，喂一段合成音频（没有真人
     说话，只验证协议/模型能跑通，不代表识别准确率），打印识别出的语言/情绪/声音事件字段。
  2. 想验证真实识别效果：录一段 16kHz 单声道 WAV，跑
     `scripts/install_sensevoice.sh --sample ~/Desktop/my-voice.wav`。
  3. 重启语音网关后，日志应出现 `asr_fallback engine=sensevoice status=ready reason=ok`；
     `gateway-status.json` 出现 `asr_active`（`"cloud"`/`"local"`，最近一次用了哪个引擎）与
     `asr_fallbacks`（累计兜底次数）。
  4. 断网或让百炼 key 失效后说一句话，应仍能得到转写（来自本地），且 `asr_fallbacks` 计数增加。
- **性能**：`asr_affect` 开启时，每一句云端已经识别成功的话也会并行跑一次本地 int8 CPU 解码，只借用它的情绪/事件标签。**本地解码有短超时**（`asr_affect_timeout_seconds`，默认 1.5 秒，1–10 秒可配），超时即丢弃情绪/事件、不阻塞也不拖慢云端那句话的响应；CPU 峰值占用大致翻倍但持续时间受上限约束，所以默认关闭；只想要兜底能力（不要情绪/事件补充）保持默认 `asr_affect: "off"` 即可。详见 `voice/voice_sensevoice.py` 的 `self_evaluate()`。
- **许可**：sherpa-onnx 引擎 Apache-2.0，可完全掌控；SenseVoice 模型许可（FunASR/SenseVoiceSmall）
  **待核实，由 Sir 判断**是否接受用于常驻服务。

## 3. CAM++ 声纹模型（现有，待补全说明）

- **能力**：判断说话人是否为 Sir（`voice/voice_speaker.py`）。
- **装到哪里**：`~/.jarvis/models/campplus.onnx`；参考声纹缓存 `~/.jarvis/speaker-owner.npy`。
- **下载来源 / 安装脚本 / 验收**：待补。
