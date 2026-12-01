# 边用边进化：先攒数据，再谈小模型

给谁看：要判断"SetFit / Chronos 到底上了没有、数据攒到哪了、能不能启用"的人。
结论先说：**现在一个可训练样本都还没有**（新装的数据目录里 `learning.db` 是空的）。
这一批只做三件事——**采集合规地记下来、离线比一比、训练入口留好**；没有任何模型参与判断。

依据：`docs/planning/CAPABILITY_ABSORPTION_PRINCIPLES.md` 4.6 节、
`docs/research/next_features_decision_table_20261024.md` 第 0 节（18 SetFit / 24 Chronos）与 §E。

---

## 1. 采什么，不采什么

台账是一个 SQLite 文件：`<数据根>/learning.db`，权限 0600，属主只能是当前用户，拒绝符号链接。

| 表 | 一行是什么 | 关键字段 |
|---|---|---|
| `judgments` | 产品**已经做过**的一次结构化判断 | `task`、`features`（结构化特征）、`label`（当时的结论）、`source`、`confidence`、`outcome`（事后真值） |
| `observations` | 一个时序点，数值来自**已有账本** | `series`、`value`、`unit`、`meta` |
| `models` | 一次离线评估的产物登记 | `task`、`kind`、`metrics`、`baseline`、`status`（只会是 `candidate`） |

### 不采什么（这条比采什么更重要）

- **不存用户原话**。输入只算一个 sha256 存在 `input_sha256`，用来去重和日后回查；原文用完即弃。
  `packaging/test_learning_ledger.py::test_raw_input_is_never_stored_anywhere` 会往库里写一条带独特
  字符串的输入，然后把 `learning.db`（含 `-wal`/`-shm`）整份按字节搜一遍，UTF-8 / UTF-16-LE / UTF-16-BE
  三种编码都不允许出现；再把每张表每一行读出来，确认文本列里也没有。
- **不存事实内容、不存生成的台词**。`dialogue_intent` 的特征里只有意图开关（`comply`、
  `literal_only`、`proactive` …）和风格数值（`formality`、`sarcasm` …），没有 `emotion` 那句话，
  也没有 `answer_fact` 的正文。
- **不存健康读数**。`health_rule` 只记"哪条规则触发了"（`resting_heart_rate_high` 等）、输入里
  出现了哪些字段名、告警条数和严重度；具体心率/血氧/睡眠小时数不落盘
  （`test_health_rules.py::test_shadow_records_rule_verdict_without_readings` 会断言读数不在特征里）。
- **不新造指标**。时序点只从已有的 `semantic_usage.json`（token 计量）和 `daemon.db`
  （`cognitive_rounds` 的成功/失败轮次）抄；文件不在、当天没有数字，就**不写**这一点，不补 0。
- **凭据不进日志**。采集失败只记 `warning` 事件名 + 异常类型名，不记路径、不记内容。

### 采集点（只有这三处，都是"只采集，不改决策"）

| 位置 | task | label | 说明 |
|---|---|---|---|
| `dialogue_affect.prepare_turn` 末尾 | `dialogue_intent` | `Decision.action` | 主脑每轮最终选择的动作，天然带标签 |
| `health_rules.evaluate` 之后 | `health_rule` | 触发的规则 ID（或 `no_alert`） | 这就是**基线** |
| `learning_ledger.collect_hourly` | `tokens_spent` / `tasks_completed` / `errors` | — | 每小时一个点，由守护进程调度（见 §7） |

`Decision` 里目前没有置信度，所以 `confidence` 一律写 NULL，不编一个数字。

---

## 2. 三档开关

环境变量 `JARVIS_LEARNING_MODE`：

| 值 | 行为 |
|---|---|
| `off` | 完全关。采集函数在读文件系统之前就返回，**零写入、零 I/O、不建库**（`test_off_mode_creates_no_learning_database`、`test_off_mode_writes_nothing_and_creates_no_file`） |
| `shadow`（**默认**） | 只采集。台账里的任何东西都不参与决策；关掉采集后决策结果、`system_prompt` 逐字节一致（`test_shadow_does_not_change_the_decision_or_prompt`） |
| `active` | **本批有意不实现**。设成 `active` 会被当成 `shadow` 处理并打一次 warning（`learning_mode_active_not_implemented_treated_as_shadow`） |

为什么不实现 `active`：`active` 意味着"读已批准模型去影响真实判断"。模型还没训练、没批准，
一个手滑的环境变量就能把未经验证的小模型放进决策链，这个风险不值得。等 §5 的验收条件真的满足、
Sir 批了，再接推理路径。未知取值同样回落 `shadow`（宁可采数据，不可悄悄启用）。

---

## 3. 导出

```sh
python3 packaging/learning_ledger.py --data-dir ~/.jarvis/sessions stats
python3 packaging/learning_ledger.py --data-dir ~/.jarvis/sessions export --task dialogue_intent --limit 500
python3 packaging/learning_ledger.py --data-dir ~/.jarvis/sessions prune --days 180
```

- `stats`：按 task / series / status 的计数、最早与最新时间、文件字节数。**只读**，库不存在就返回
  `"database": false`，不会顺手建一个。
- `export`：返回可训练样本 `{id, created_at, features, label, confidence, source, outcome}`。
  **不导出 `input_sha256`**——短消息的哈希本身就是"猜中了没有"的验证器。
- `prune`：删 `--days` 之前的行，返回各表实际删除条数。默认保留 180 天，上限 3650 天。

容量上限（超出自动删最旧的）：`judgments` 10 万行、`observations` 5 万行、`models` 2000 行。
计数检查每 256 次写入做一次，正常路径是 O(1)。

---

## 4. 怎么评估

```sh
python3 packaging/learning_eval.py --data-dir ~/.jarvis/sessions baseline --task dialogue_intent
python3 packaging/learning_eval.py --data-dir ~/.jarvis/sessions compare --task dialogue_intent --file preds.json
python3 packaging/learning_eval.py --data-dir ~/.jarvis/sessions train --task dialogue_intent
```

`preds.json` 两种形状都收：`{"<sample_id>": "<label>", ...}` 或
`[{"id": 1, "label": "normal"}, ...]`。

### 判定规则（`learning_eval.evaluate`）

1. 只拿**有 `outcome` 的样本**参与比较。没有事后真值就没有对错，预测再好也不算数。
2. 基线 = 台账里当时记下的规则结论（`label`），准确率对 `outcome` 算。
3. 参与比较的样本数 < **200** → 直接返回 `insufficient_data`，`recommendation=keep_collecting`，
   **不会**给"更好"，也不会写 `models` 行（`test_perfect_predictions_on_short_data_are_still_insufficient`
   专门用 100% 正确的预测验证这一点）。
4. 样本够时同时看两件事：
   - 准确率增益 ≥ **0.03**（3 个百分点）；
   - McNemar 精确检验（只看两边不一致的样本）单侧 p < **0.05**。
   两条都满足才判 `better`；增益 ≤ -0.03 判 `worse`；其余（含"涨了但统计上不显著"）判 `equal`。
5. 只有判 `better` 时才写一行 `models`，`status='candidate'`。`equal` / `worse` 什么都不写。

CLI 退出码：`0` 正常、`2` 数据不足（不是错误，是"还没到时候"）、`1` 输入有问题。

---

## 5. 什么条件下才算"胜过基线"

同时满足，缺一不可：

- 同一个 task、同一批**有 outcome** 的样本上比较；
- 样本 ≥ 200（现在离这个数还很远）；
- 准确率高出基线 ≥ 3 个百分点，且 p < 0.05；
- 连续两次评估（不同时间段）都判 `better`——一次赢可能是运气；
- 然后是 **Sir 批准**：`learning_eval.request_activation()` 只返回一个
  `{"status": "approval_required", "approval_flow": "self_evolution (Sir)"}` 的交接单，
  不改任何状态。`models.status` 只能由审批通过后的分支去改，本批代码里**没有任何一行**会写
  `active`。

换句话说：代码能说"它赢了"，但**不能**说"那就用它"。后者是 Sir 的事。

---

## 6. SetFit 与 Chronos：现在是占位，不是实现

`train_setfit(task)` / `train_chronos(series)` 现在**只做两件事**：检查依赖能不能导入、
数一数有没有足够的样本，然后返回一个说明。它们**不训练、不联网、不下载权重**。

| | SetFit | Chronos |
|---|---|---|
| 包 | `setfit` | `chronos-forecasting` |
| 用途 | 小样本分类（`dialogue_intent`、`health_rule`） | 时序预测（`tokens_spent`、`tasks_completed`、`errors`） |
| 依赖缺失时返回 | `{"status": "dependency_missing", "dependency": "setfit", "hint": {...}}` | 同上；样本点 < 720 时状态改为 `insufficient_data` |
| 安装命令（**未在本环境验证**） | `python3 -m pip install --require-hashes -r packaging/requirements-learning.txt` | 同上 |
| 装到哪 | 引擎虚拟环境（`packaging/runtime/engine-venv`） | 同左，只跑 CPU 推理 |
| 许可（**未验证**） | SetFit 库 Apache-2.0；它拉进来的 sentence-transformers 主干另有许可，需单独核对 | `chronos-forecasting` Apache-2.0；Amazon Chronos 权重另有条款，需单独核对 |
| 首次联网 | sentence-transformers 会去下主干权重 | 会去 Hugging Face hub 下权重 |
| 验收 | `evaluate` 在 ≥200 条有 outcome 的样本上判 `better` | 滚动起点误差胜过移动平均基线 |

注意：`packaging/requirements-learning.txt` **目前不存在**，是留给接线人的占位；真装之前先把
版本和哈希钉死，再补这一行文档。许可条款我没有在联网环境核实过，**按"未验证"对待**，
上线前必须人工核对一遍再引用。

---

## 7. 需要主会话接线的地方

1. **守护进程调度**（`daemon_wiring.py`，本批没改）：
   `learning_ledger.collect_hourly(root)` 是幂等的（同一小时同一 series 只写一次），
   放在 `background()` 每 tick 调一次即可，代价是两次文件 stat。
2. **登记**（`integration_registry.py`，本批没改）：`learning_ledger` / `learning_eval` 两个模块
   要加进 `_DECLARATIONS`，测试文件填 `test_learning_ledger.py` / `test_learning_eval.py`。
   没登记之前契约测试的"未登记组件"检查会失败，这是预期的。
3. **审批激活**：`self_evolution` 现在审的是技能代码（`EvolutionProposal` + `SkillManifest`），
   不吃模型产物。要真正激活，得让审批面接受 `models.id`，通过后再改 `status`。
   `learning_eval.request_activation()` 已经把交接点留好，没自己实现。
4. **反馈回路**：现在没有任何地方写 `outcome`，所以台账里全是无标签样本，`evaluate` 永远
   `insufficient_data`。这是最该补的一环——比如健康告警后来被 Sir 确认/否掉、对话选择后来
   被纠正，都可以 `learning_ledger.record_outcome(root, judgment_id, outcome)` 回填。
5. **`dialogue_affect` 的置信度**：`Decision` 不暴露 appraisal，所以 urgency/hostility 这些
   最有信息量的特征还采不到。要补得动 `affect_engine`（本批范围外）。

---

## 8. 现在还没有数据：多久以后再看

诚实版：**今天为止，判断样本 0 条、有 outcome 的 0 条、时序点 0 个。**

按每天几十轮对话、每天 24 个时序点估：

| 想要 | 大概需要 | 最早什么时候值得跑一次 `evaluate` |
|---|---|---|
| 200 条有 outcome 的 `dialogue_intent` 样本 | 得先有 outcome 回路，再跑 1–2 周 | 接上反馈后约 2 周 |
| 720 个 `tokens_spent` 点（Chronos 起步） | 每天 24 点 → 30 天 | 约 1 个月 |
| 两个月的时序（决策表 §E 的"攒 1–2 个月再测"） | 60 天 | 约 2 个月 |

在那之前，`evaluate` 会一直回 `insufficient_data`，这是**正确行为**，不是 bug。
这期间唯一该做的事就是：让它安静地采，别去动它。

---

## 9. 已知限制

- 只存特征和哈希，**不能**训练"看原文"的模型；要文本模型得另外设计（并且会碰到存原话的隐私红线）。
- 基线用的是"当时记下的规则结论"，不是把规则重放一遍；如果规则的输入特征没采全，基线就是近似值。
- 符号检验假设不一致样本可交换，是道门槛，不是保证。
- `prune` 只按时间删，不按 task 删；想只清某一类得自己写 SQL。
- 并发：进程内多线程写是安全的（首次建库有锁），多进程靠 SQLite 的 WAL + `busy_timeout=2s`，
  极端争用下会丢一条采集（记 warning），**不会**影响主流程。
- 每次写入约 4 ms（本地 SSD，WAL，含一条 INSERT 和一次 cap 计数），`enabled()` 约 2 µs；
  也就是说 `off` 模式对每轮对话的代价可以忽略。

---

## 实体抽取（GLiNER）影子对比

**是什么**：用开源库 `gliner`（Apache-2.0）和多语言模型 `urchade/gliner_multi-v2.1`，在
`memory_distiller` 完成自己的偏好/假说抽取之后，**紧接着**对同一批观察文本再跑一次 NER，
把结构化对比指标写入 `learning.db`（`task=entity_extraction`），**不改变 distiller 的任何输出**。

**为什么是影子**：`gliner_multi-v2.1` 需要 torch，加载约 1 GB 权重，首次冷启动数秒。
在还没有 baseline 数据之前强制启用会拖慢每次 distillation；等积攒了足够的 `judgments`
行再决定是否升为正式路径。

**开关**（环境变量）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `JARVIS_GLINER_MODE` | `off` | `off` 完全不 import gliner；`shadow` 采集对比指标 |
| `JARVIS_GLINER_LOCAL_ONLY` | `1` | 运行时只读本地 HF cache，不联网拉模型 |

**指标结构**（存入 `judgments.features`，不含任何原始文本）：

```json
{
  "gliner_available": true,
  "current_count": 3,
  "gliner_count": 5,
  "overlap_count": 2,
  "gliner_only_count": 3,
  "current_only_count": 1,
  "gliner_label_histogram": {"person": 2, "location": 2, "project": 1}
}
```

**安装**：先填好 `packaging/requirements-entities.lock`（有网机器上跑
`pip-compile --generate-hashes`），再跑：

```bash
scripts/install_gliner.sh --allow-unhashed --download-model
```

`--download-model` 把模型预下到 HF cache；之后运行时 `JARVIS_GLINER_LOCAL_ONLY=1`
不再联网。

**代码位置**：
- `packaging/entity_extractor.py` — `GlinerExtractor`、`compare()`、`shadow_run()`
- `packaging/test_entity_extractor.py` — 单元测试（fake GLiNER，无网）
- `packaging/requirements-entities.txt` — 顶层版本锁
- `scripts/install_gliner.sh` — 安装与自检脚本
