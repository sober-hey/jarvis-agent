# 开源项目与专精模型独立评审（2026-10-24）

> **v2 修订（同日，按所有者指令）**：第 0 节按 [`docs/planning/CAPABILITY_ABSORPTION_PRINCIPLES.md`](../planning/CAPABILITY_ABSORPTION_PRINCIPLES.md) 重评，**取代第 1、4、5 节中的"否决/推迟"结论**。原 v1 评审把"JARVIS 已有""当前用不上""许可受限"当作拒绝理由，违反能力吸收原则。第 2、3 节的来源核查与现状盘点仍然有效。

## 0. 按能力吸收原则重评（现行结论）

原则：每个候选都与 JARVIS 现有实现正面对比，以 JARVIS 自己的评测为准，谁好用谁；能扩展能力边界的纳入能力池按需调用；许可与资源只决定"怎么用"。

| 候选 | 支柱 | JARVIS 现有对应 | 对比方式 | 现行决定 |
|---|---|---|---|---|
| BGE-small-zh-v1.5 / BGE-M3 / Qwen3-Embedding-0.6B | 长期记忆 | 纯词法 FTS5 + bigram（无语义检索） | 三者 + 现有 FTS5 在同一记忆评测集（≥100 题，中英、同义改写、无答案）比 Recall@5 / 延迟 / 内存 | **采用**（选型按实测）；与 FTS5 混合 |
| Jina Reranker v2 / bge-reranker-v2-m3 / GTE 重排 | 长期记忆 | 无重排 | 在上面召回结果上比 nDCG / 引用正确率 | **纳入**，随检索一起测（Jina 仅个人使用、不入库） |
| GLiNER | 长期记忆 | deepseek-flash + 规则抽取 | 在真实对话/日志上比实体 F1、成本、延迟 | **待测对比**，更好就替换或作预筛 |
| SenseVoiceSmall | 全知全能 / 自我感情 | 实时用云端 qwen3-asr-flash；本地 SenseVoice 只用于离线转写；情绪仅透传云端字段 | 同一批真实录音比 CER、延迟、情绪与声音事件标签 | **采用**：至少作云端故障兜底；若更准则升为主路；情绪/事件标签接入情感系统 |
| F5-TTS | 自我感情（声音人格） | 火山思思、CosyVoice 克隆、Piper 英文贾维斯 | 试做"会说中文的贾维斯"克隆音，与现有声音盲听对比自然度、延迟 | **待测对比**；权重 CC-BY-NC，仅个人使用、本机下载 |
| fastText / OpenLID | 全知全能 | 规则判语种（voice_piper.detect_language、senses/speech.language）+ ASR 语种标签 | 中英混合短句、代码片段上比准确率 | **待测对比**，更准就替换规则 |
| Laya / Kev / SetFit | 全知全能（快速判断） | think_controller 规则路由（未接线）；无廉价预筛 | 从日志建标注集，比"唤醒主脑与否 / 主动消息该不该发 / 意图路由"的准确率、校准、成本 | **待测对比**；先影子模式，只提议不执行 |
| LocateAnything（优先 MLX 8bit 版，次选 C++ 移植） | 全知全能（看见） | 单次拍照描述，无定位 | 新能力：照片/截图中找目标、返回框；与通用多模态主脑定位比命中率 | **纳入能力池**；先做"在图里找东西"，接鼠标点击须等 GUI 操作层与审批门；权重仅研究/非营利，个人使用、本机下载 |
| Real-ESRGAN / Big-LaMa | 全知全能（图像） | 无 | 新能力：超分、擦除修补，作为按需工具 | **纳入能力池**，按需加载 |
| Chronos-Bolt / Chronos-2 | 全知全能（预测） | 长测后 OLS 趋势分析 | 对资源占用、预算消耗等序列与朴素基线做滚动回测 | **纳入**，待积累数据后测；不用于医疗判断 |
| humanities-thesis-skill | 全知全能（研究） | 无研究技能；技能系统不兼容 SKILL.md | — | **采用**：先让 JARVIS 技能系统支持 Agent Skills（SKILL.md）标准，再导入；其检索脚本已知崩溃（Issue #3）与数据源失效（#4）由我方修复后使用 |
| anatomy | 全知全能（讲解） | 无 | — | **采用**为技能（同上，依赖 SKILL.md 兼容） |
| nexu-io/open-design | 全知全能（设计） | 无设计/动效能力 | 新能力：让 JARVIS 能按需做幻灯片、海报、界面、短动效 | **纳入**为外部工具（CLI/MCP），在隔离目录运行 |
| YzAzi/opendesign（DES-2） | 自我进化（开发流程） | contracts/、PROJECT_STATE 等 | 仓库无法核实存在、无许可证 | **资料不足**：无法采用不存在的仓库；如所有者能提供链接再评 |

**新发现的底层缺口（因本次评审暴露）**：JARVIS 技能系统只认 `manifest.json + skill.py`，不支持业界通行的 Agent Skills（SKILL.md）格式，导致 humanities-thesis、anatomy、nanoMuse 内置技能等都无法直接吸收。应作为"自我进化"支柱的基础设施优先补齐。

**执行顺序（价值 × 准备度）**：
1. 长期记忆：建记忆评测集 → 嵌入模型三选一 + 重排对比 → 混合检索接入（影子模式起步）。
2. 声音与听觉：SenseVoice 对比与兜底 → 语种识别对比 → F5-TTS 中文贾维斯音色试做。
3. 技能系统支持 SKILL.md → 导入 humanities-thesis、anatomy 等。
4. 视觉/图像能力池：LocateAnything（MLX）、Real-ESRGAN、LaMa 作为按需工具。
5. 快速判断：Laya / Kev / SetFit 与规则、廉价模型对比。
6. open-design 工具接入；Chronos 待数据积累。

---

> 以下第 1–7 节为 v1 原文，保留作追溯；**结论以第 0 节为准**。

> 评审对象：`优秀项目借鉴/JARVIS 开源项目与专精模型：综合研究及独立评审交接 v2.0.md`（下称「原报告」）。
> 方法：原报告逐节通读；对 JARVIS 现有代码做只读能力盘点（带 file:line）；对关键外部事实做网络检索核实。
> 边界：**未下载、未运行任何候选模型或仓库**；性能数字均未在本机实测；本报告不构成安装授权。

## 1. 结论摘要

原报告的态度是对的：先查现状、分清代码许可与权重许可、小模型不能直接拿执行权。但它写于不了解 JARVIS 真实代码的前提下，有三处需要纠正：

1. **DES-2 `YzAzi/opendesign` 无法核实存在**。原报告标为「已核对·公开资料」，但检索不到该账号或仓库；功能描述最接近的是 `Conzept-Sparx/opendesign`（0.1 预览版，做的是"需求 → React 原型"可追溯，不是代码变更控制）。按「资料不足 + 来源可疑」处理。
2. **SenseVoiceSmall 已经在用**：JARVIS 的离线生活记录转写本就用本地 sherpa-onnx SenseVoice int8（`voice/voice.py:200-235`）；实时语音走云端 qwen3-asr-flash。
3. **语言识别已有三处**（`packaging/senses/speech.py:47-54`、`voice/voice_piper.py` 的 `detect_language`、ASR 返回的 language 字段），fastText/OpenLID 没有缺口可填。

**首批只建议 2 项，第 3 项作为后续：**

| 优先 | 能力 | 选型（与原报告不同处） | 解决的真实缺口 |
|---|---|---|---|
| 1 | **语义记忆检索**（向量 + 现有 FTS5 混合） | 不选 BGE-small-zh-v1.5，改选 **BGE-M3**（MIT，多语言，自带稠密+稀疏）或 **Qwen3-Embedding-0.6B**（Apache-2.0，C-MTEB 检索约 71） | 全部记忆库都是词法检索，同义换说法就找不回（`inner_loop_fts.py:5` 明写无向量）；且 JARVIS 现在中英双语 |
| 2 | **本地 SenseVoice 作云端 ASR 的故障兜底** | 原报告当成"新模型研究"，实际模型已装在本机 | 云端识别一断，语音就全哑；本地模型已就绪，成本最低、最直接提升"不停摆" |
| 3（后续） | **电脑操作：先确定性无障碍接口，后视觉定位** | LocateAnything 推迟；优先 macOS Accessibility | JARVIS 目前完全没有 GUI 操作能力（无 AX、无鼠标键盘）；视觉定位是第二层，不是第一层 |

## 2. 来源与身份核查

| 编号 | 项目 | 核实结果 | 许可 |
|---|---|---|---|
| LOC-0 | nvidia/LocateAnything-3B | 存在；Eagle VLM 家族；另有社区 MLX 8bit、GGUF、FP8 转换版 | **NVIDIA 非商业许可：仅学术与非营利研究**；内含 Qwen2.5-3B（Qwen Research License）；转换版沿用同一限制 |
| LOC-2 | mudler/locate-anything.cpp | 未独立核实（GitHub 页面在本环境不可直连） | 受上游权重许可约束 |
| HUM-1 | ganzhi-black/humanities-thesis-skill | 存在，MIT，约 660 星 | MIT；但 **Issue #3：`scripts/search.py` 缺导入，任何检索都会 NameError 崩溃；Issue #4：NCPSSD 404、万方/Google Scholar 静默返回 0 条** |
| DES-1 | nexu-io/open-design | 存在，Apache-2.0，非常活跃 | Apache-2.0 |
| DES-2 | YzAzi/opendesign | **检索不到**；功能相近者为 Conzept-Sparx/opendesign（0.1 预览） | 未知 |
| M-01 | Laya（NandhaKishorM/laya） | 存在，Apache-2.0；ModernBERT-large 421M（英文）/ mmBERT 322M（多语言） | Apache-2.0；Issue #1197 报告主动/被动语态分类严重偏置 |
| M-02 | Kev（jaredpalmer/kev） | 存在，1.0 版 0.8B/4B/9B/27B，Qwen3.5 底座，支持 MLX | Apache-2.0 |
| M-06 | BGE-small-zh-v1.5 | 存在，MIT；24M 参数、512 token，中文专用、较旧 | MIT |

## 3. JARVIS 现状与能力缺口（只读盘点）

| 能力 | 现状 | 缺口 |
|---|---|---|
| 记忆检索 | 全部词法：FTS5 trigram + CJK bigram（inner_loop_fts、product_memory、knowledge_graph、sir_profile）；无向量、无重排、无召回评测（`product_memory.py:91` 列为待办） | **有** |
| 实体抽取 | memory_distiller 用 deepseek-flash + 规则；kg_projector 纯规则 | 无明显缺口 |
| 任务路由 | think_controller 十层本地规则，**未接线**；无廉价模型预筛 | 有，但无标注数据 |
| 语言识别 | 三处已有 | 无 |
| ASR | 实时：云端 qwen3-asr-flash；离线：本地 SenseVoice int8；声纹：CAM++ | **云端断供无本地兜底** |
| TTS | 火山（思思）、百炼 CosyVoice 克隆、Piper 英文贾维斯、macOS say | 无 |
| 视觉 | 单次拍照 + 云模型描述；无 OCR、无定位、无屏幕操作 | 有（但前置条件缺） |
| 技能 | 格式为 manifest.json + skill.py，**不兼容 SKILL.md**；生产技能数量约 0 | 格式不通 |
| 需求追踪 | contracts/ 28 个、docs/planning 13 个、PROJECT_STATE 52KB、审计台账 | **过多而非过少** |
| 图像处理 / 时序预测 | 无；资源趋势只有长测后 OLS 分析 | 无真实需求 |

## 4. 逐项裁决

| 候选 | 裁决 | 理由 | 反对理由 / 失败案例 |
|---|---|---|---|
| **语义检索（M-06 换型）** | **修改后接受** | 真实缺口；改用 BGE-M3 或 Qwen3-Embedding-0.6B；常驻独立子进程（同 Piper worker 模式）、与 FTS5 做 RRF 融合；**先建 ≥100 条有标准答案的召回评测集，再接入**；接入思考上下文时沿用 `JARVIS_SIR_MEMORY_MODE` 的影子模式 | 0.6B 模型常驻约 1–2GB 内存，与 16GB 上的其他进程争用；思考预算对上下文极敏感（10-19 曾致成功率 75%→50%）；若评测集上不优于 FTS5 就停 |
| M-07 重排序 | 推迟 | 先证明向量召回本身有增益；Jina v2 有非商业风险，届时改用 bge-reranker-v2-m3 | 多一次推理延迟，候选少时收益小 |
| M-04 GLiNER | 否决（当前） | 蒸馏已用廉价模型 + 规则，且刚加防幻觉校验；新增实体库只会多一个错误源 | — |
| **M-08 SenseVoiceSmall** | **修改后接受** | 不是"新研究"，而是把已安装的本地模型接成**云端 ASR 故障兜底**；其输出的情绪/声音事件标签可替代目前仅透传的云端情绪字段 | 本地识别方言/专业词可能弱于云端；只在云端失败时启用，不做主链 |
| M-01 Laya / M-02 Kev / M-03 SetFit | 资料不足（推迟） | JARVIS 没有路由标注数据，think_controller 本身未接线；最有潜力的用法是"外发前护栏"（这条主动消息该不该发）而非替代主脑 | Laya 已知分类偏置；多一个常驻服务的维护成本可能高于省下的调用费 |
| M-05 fastText / M-13 OpenLID | 否决 | 语言识别已有三处 | 重复建设 |
| M-09 F5-TTS | 否决 | 部分权重 CC-BY-NC-4.0；已有三套 TTS | — |
| M-10 Real-ESRGAN / M-11 Big-LaMa | 否决（对 JARVIS 核心） | 无图像产线；若做漫剧素材，作为独立创作工具在 JARVIS 之外使用 | — |
| M-12 Chronos | 否决 | 没有运维时间序列；长测 OLS 已够用 | 数据不足时预测不如朴素基线 |
| LOC-0/1/2 LocateAnything | 推迟 | JARVIS 尚无任何 GUI 操作层与执行前审批门；应先做 macOS 无障碍接口（确定性）+ 审批，视觉定位作为回退。许可仅限学术/非营利研究，个人助理是否属"研究"存疑。届时优先评估社区 MLX 版而非 CUDA 封装 | 误点删除/支付的风险；3B 模型在 16GB 上与其他服务争用 |
| HUM-1 学术技能 | 修改：在 JARVIS 之外用 | 当前核心检索脚本有崩溃 bug、多个中文数据源失效；JARVIS 技能格式不兼容 SKILL.md。若 Sir 写论文，可直接在 Claude Code / Cowork 里用其**写作规范与审查规则**，不要接入 JARVIS | 规则只查表面信号，不能证明引用真实 |
| DES-1 open-design | 修改：作为开发工具，不进 JARVIS | 可用于设计 JARVIS 的 Web 控制台与动效，产物再由开发流程接入；不进入运行时 | 插件可能有网络/写盘权限，需在隔离目录使用 |
| DES-2 需求控制层 | 否决 | 仓库身份无法核实、无许可；JARVIS 的问题是规范文档**过多**导致互相矛盾（审计 C7），再加一套事实来源只会更乱 | — |
| anatomy-1.1.0（目录中另附） | 不适用 | Claude Code 技能，把概念画成交互式立体图；是写文档的工具，与 JARVIS 运行时无关 | — |

## 5. 首批两项的实施方案（待所有者批准后执行）

**A. 语义记忆检索**
1. 先做评测：从 mind.db / product_memory 抽取并人工确认 ≥100 条"问题 → 应召回的记录"（含中英文、同义改写、无答案项），用当前 FTS5 跑基线 Recall@5。
2. 独立 venv（`~/.jarvis/embed-venv`）+ 常驻 worker 子进程，模型二选一做对照；向量存同库新表（sqlite BLOB，<5 万条用内存余弦即可，无需向量数据库）。
3. 与 FTS5 结果做 RRF 融合；只在评测集上 Recall@5 显著提升（目标 +10 个百分点以上）才进入影子模式，再由开关接入思考上下文。
4. 止损：内存峰值 >2GB、单次查询 p95 >300ms、或评测无增益 → 停用，保留 FTS5。

**B. 本地 SenseVoice ASR 兜底**
1. 在语音网关识别路径加一层：云端 qwen3-asr 失败或超时 → 改用本地 SenseVoice（模型路径沿用 `voice/voice.py` 的 LifelogASR 配置）。
2. 网关状态暴露当前识别来源；兜底不重复识别同一段音频两次。
3. 测试：模拟云端断开时整轮语音仍能完成；本地模型缺失时行为与现在一致。

## 6. 对原报告的保留与修正

- 保留：四层许可审查（代码/权重/素材/场景）、"确定性工具优先"、"小模型只提议不执行"、影子模式与止损门槛——与 JARVIS 现有原则一致。
- 修正：DES-2 身份；SenseVoice 与语言识别并非缺口；嵌入模型选型过时；底座称"Hermes Agent"——JARVIS 实际是自有守护进程 + 固定版本的 vendored agent engine，不存在"在 Hermes 上扩展工具注册"的路径。
- 未验证：本机硬件规格（原报告称 M4 16GB，仓库内无记录）；所有性能数字；LocateAnything.cpp 的 Metal 表现。

## 7. 参考来源

- [nvidia/LocateAnything-3B 模型卡](https://huggingface.co/nvidia/LocateAnything-3B)、[mlx-community 8bit 版](https://huggingface.co/mlx-community/LocateAnything-3B-8bit)
- [humanities-thesis-skill](https://github.com/ganzhi-black/humanities-thesis-skill)、[Issue #3](https://github.com/ganzhi-black/humanities-thesis-skill/issues/3)、[Issue #4](https://github.com/ganzhi-black/humanities-thesis-skill/issues/4)
- [nexu-io/open-design](https://github.com/nexu-io/open-design)、[Conzept-Sparx/opendesign](https://github.com/Conzept-Sparx/opendesign)
- [Laya](https://huggingface.co/convaiinnovations/laya)、[Laya Issue #1197](https://github.com/NandhaKishorM/laya/issues/1197)、[Kev 介绍](https://jaredpalmer.com/blog/introducing-kev)
- [Qwen3 Embedding 论文](https://arxiv.org/pdf/2506.05176)、[KaLM-Embedding-V2（含 C-MTEB 对比表）](https://arxiv.org/pdf/2506.20923)
