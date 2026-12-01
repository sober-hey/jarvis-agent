# Company 主机证据链修复 · 交接

## 0. 当前交接

- 更新时间：2026-11-14 21:20 +08:00
- 分支：`fix/company-host-evidence-20261114`
- 基线：`feature/k3.1-control-plane`（`e83422d3`）
- 当前步骤：**开工：给 Company prompt 注入主机读取的 draft 正文+行号**
- 目标文档：`docs/goals/COMPANY_HOST_EVIDENCE_GOAL.md`
- 证据：
  - run 13 / `c-94a127febf70`
  - 红队 findings：draft 正文/行号无主机读盘证据；policy/README 无主机回执
  - 任务 `t-d79e88b64fd2` step 0 产出已有，但 review fail
- 将改文件：
  - `packaging/spine_company_backend.py`
  - `tests/unit/test_spine_company_backend.py`
  - `examples/spine/rules.example.json`（收窄 Company prompt）
- 验收命令：
  - `PYTHONPATH=src:packaging .venv/bin/python -m pytest tests/unit/test_spine_company_backend.py -q`
  - 生产 GitHub upstream 事件 → Company task done + `jarvis why`
- 撞车：无；只动 Company 适配器和自己的测试/示例
- 下一步：实现 draft 主机读取；再决定是否需要 policy 的主机文件回执
