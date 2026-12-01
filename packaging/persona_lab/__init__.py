"""人格评测工具箱（非产品运行模块，评测脚本隔离在此子包）。

- `persona_eval`：评分器（规则分 + 模型盲评）。
- `persona_run`：按生产组装路径生成回复。
- `persona_bench`：跑批 CLI。

放子包而非 packaging/ 顶层，避免被 `unregistered_modules()` 的顶层产品扫描当成
未接线产品模块。用法：`python3 -m persona_lab.persona_bench ...`（工作目录 packaging/）。
"""
