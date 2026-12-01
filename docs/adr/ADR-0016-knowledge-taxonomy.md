# ADR-0016 知识分类体系（二级 taxonomy）

- 状态：已接受（P3 交付，2026-11-22）
- 关联：需求 14（全局记忆与知识体系）、`docs/adr/ADR-0015-memory-single-source.md`
- 实现：`packaging/knowledge_base.py`、`packaging/memory_index.py`

## 背景

P3 把所有可写入的记忆/知识事实收敛到 `mind.db.entries` 唯一真源，`knowledge_items`
只是可重建投影。为了让知识既可检索又受控，需要一套**封闭的二级分类**，避免自由
文本分类导致 `kg_projector` 频繁报 `unmapped`，也避免“草稿即事实”。

## 决策

采用五类一级分类，各自带固定的二级分类。一级分类的 `parent` 即写入
`mind.db.entries.category` 的后缀（`knowledge.<parent>`），并由
`knowledge_base.ensure_categories()` 播种进 `knowledge_categories` 表。

| 一级分类 | 二级分类 |
|---|---|
| 技术研究 | 模型与算法、系统与架构、开源项目 |
| 工程经验与踩坑 | 环境与构建、数据库、并发与时序、部署与运维 |
| 工具与模型评测 | 外部API、本地模型、框架与库 |
| 流程方法 | 开发流程、验收方法、复盘方法 |
| 领域资料 | 业务规则、资料索引 |

### 规则

1. **分类受控**：`propose()` 拒绝不在 `knowledge_categories` 里的一级分类；新增分类
   必须**先改本 ADR** 再改 `CATEGORIES`，并同步补 `kg_projector.CATEGORY_MAP`。
2. **草稿默认不进检索**：新知识一律 `draft`；`MemoryIndex.search(include_draft=False)`
   只看 `status='verified' AND superseded_by IS NULL`。`KB_DRAFT_RECALL_RATIO` 初值 0。
3. **`verified` 必须有证据**，三种形式之一（`verify(kind=...)`）：
   - `test_log` / `measured_record`：测试或实测记录（`evidence` 指向可复核记录 id）；
   - `independent_model_review`：独立模型复核，`verified_by` 不得是产出该条目的同一
     Session（`verified_by != source_session_id`）；
   - `sir_confirmation`：由 P1 `decision_inbox` 的答复驱动（`source_ref` 指向 inbox_id）。
4. **复用永远保留来源**：`record_reuse()` 只追加 `knowledge.reuse`，`source_session_id`、
   `source_uri`、`evidence_ids` 永不覆盖。
5. **弃用不删除**：`deprecate()` 只把 `status` 改为 `deprecated`，`body` 保留。

## 后果

- `kg_projector` 对 `knowledge.<parent>` 走 `CATEGORY_MAP` 投影为 `fact/knowledge` 节点；
  运维类别 `knowledge.verify/deprecate/reuse` 进 `SKIP_CATEGORIES`。
- 迁移（`reflection.lessons`、近 30 天研究产出）一律落 `draft`，人工/Sir 复核后才 `verified`。
- 若需第三方分类，走本 ADR 的修改流程，不在运行期动态新增。
