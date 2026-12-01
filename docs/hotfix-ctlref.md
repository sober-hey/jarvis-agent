# 控制编号误作证据：只读调查

基线：`c408f628`。生产代码与服务未改动；只用 SQLite `.backup` 生成的私有副本查询，副本目录权限 `0700`，数据库权限 `0600`。不记录正文或真实引用值。

## 五个整批隔离的调用

按 `model_call.id` 配对 `model_response.payload.call_id`、`ref_normalized` 与 `validation_degraded`，并与 daemon 的 `IncompleteThoughtWrite` 时间相邻记录核对：

| 模型轮号 | 原始念头 | 隔离丢弃 | 移除控制引用次数 | 允许引用数 |
| --- | ---: | ---: | ---: | ---: |
| 8892 | 3 | 3 | 5 | 1 |
| 8900 | 4 | 4 | 4 | 1 |
| 8904 | 3 | 3 | 4 | 1 |
| 8905 | 3 | 3 | 4 | 1 |
| 8906 | 3 | 3 | 2 | 1 |

逐条按失败响应 `refs` 精确分类后，移除的 19 个引用中有议题 `gap:` 5 个、`belief:` 8 个和 K0 `turn_id` 6 个；五轮没有 `job_id` 引用。
五轮各有 3 条 `topic_escalations`，以及 K0 的 `turn` 和 1 条 `requests`；`results` 为空。逐个检查这些对象的全部字符串值：与同一历史上下文按 `InnerLoop.outreach_refs` 规则重建的允许引用集合交集均为零。唯一允许引用的是时钟事件；其他证据块均为空。因此议题或 K0 拒绝回执没有同时展示可引用的支持来源，不能给它们添加或替换出一个引用。

旁邻的 8893 轮原有 4 条念头、仅丢弃 3 条，保留一条时钟引用，不混入上述五轮。

## 修复边界

只在提示确实包含治理控制编号时说明 `topic_escalations.topic` 和 `k0_feedback` 的 `turn_id` / `job_id` 的用途，禁止把它们当证据。要求只引用输入中确实存在、且能支持结论的来源；没有依据用 `idle` 和空 `refs`。

不修改 `outreach_refs` / `allowed_refs`，不把控制编号重写成其他引用，不放宽证据隔离，不把时钟当作议题或执行结果的依据。没有可展示的证据时，只能澄清提示，不能保证真实模型不再犯错。真实模型行为验收由 Hermes 的影子思考另行完成。

## `missing_envelope_key` 只读追踪

代码来源：`validate()` 在 `inner_runtime.py` 将若干缺失的列表键填为 `[]`，把受跟踪的键名加入 `envelope_missing` 后仍返回已校验结果；随后 `InnerLoop.step()` 在校验成功路径以 `validation_degraded` 写入 `reason=missing_envelope_key` 和 `filled_keys`。这是一条校验降级审计记录，不在自身 payload 写 `dropped_count`。`thought_call_complete()` 只根据 `model_response.thoughts` 数量减去 `validation_degraded.dropped_count` 计算期望保存数，因此该审计行本身不扣减已保存念头，也不使有已保存念头的调用失败。

生产只读 SQLite 按类别/计数查询：共 1,642 个调用带此原因；缺失字段共 2,913 次（`outreach_intents` 1,550、`knowledge_gaps` 810、`belief_updates` 538、`resolved_questions` 15）。没有调用缺少 `thoughts` 键；1,606 个调用至少保存一条念头。90 个调用同时存在其他 `dropped_count` 降级，不能把该类调用的作废归因于 `missing_envelope_key`。查询未读取或打印任何正文。

结论：本次生产样本中的 `missing_envelope_key` 是非 `thoughts` 列表的填空审计记录，不是作废原因；它可与独立的念头丢弃记录并存。缺少 `thoughts` 的反事实形状未在该生产计数中出现，不能从这些计数断言该形状会完成；此项不在本次改动范围，未修。
