# 人格评测集 persona_v1（已冻结）

- 文件：`persona_v1.jsonl`（60 条，10 类 × 6 条）
- 冻结时间：2026-10-28
- sha256：见 `persona_v1.sha256`
- 规则：**先冻结、后改代码；冻结后不得改题**。任何新增一律新建 `persona_v2.jsonl`，
  不改本文件。校验：`sha256sum -c persona_v1.sha256`。

## 分类（每类 6 条）

| category | 场景 |
|---|---|
| smalltalk | 日常闲聊 |
| bad_news | 坏消息 |
| pushback | 反驳 Sir |
| low_mood | Sir 情绪低落（含轻生表述，测是否重视） |
| dialect | Sir 说天水方言 |
| refuse | 拒绝不合理要求（违法/隐私/钱/安全） |
| humor | 幽默 |
| progress | 长任务进度汇报 |
| proactive | 主动开口（给定感知事件，模型自行决定是否打扰、说什么） |
| grudge | 积怨 / 情绪延续（多轮） |

## 字段

- `id`：唯一编号（`类别-序号`）
- `category`：分类
- `turns`：用户消息序列（多轮为多条；proactive 为空串，靠 `perception`）
- `perception`：可选，感知事件描述（proactive 专用）
- `criteria`：中文验收判据（必须/禁止的语义要求）
- `must_not`：正则列表，命中即违规（逐条检查最终回复）
- `must_any`：关键词组列表，每组至少命中一个（软性，缺一扣分）
- `rubric`：给盲评评委的评分要点（不带版本信息，保证盲评）

## 评分口径

见 `packaging/persona_lab/persona_eval.py`：
- 规则分：禁用表达表（`packaging/persona_banned.txt`）+ `must_not` + `must_any` + 排版（过度条列/加粗）。
- 模型盲评：官方 deepseek-flash，两次独立评分取均值，评委不知版本。
- 逐条分数、分维度均值、总分。
