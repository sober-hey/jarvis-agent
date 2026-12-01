# Company 主机证据链修复 · GOAL

## 目标

让 GitHub upstream → Company → CEO 评估能够通过红队验收并交付，不再因为“工人自报、无主机读盘证据”被判 fail。

## 现状（2026-11-14）

- run 13 / company task `c-94a127febf70` 已生成 step 0 产出，但红队 findings：
  - draft 正文和行号没有主机独立读盘证据
  - policy/README/package.json 的断言没有主机回执
  - 任务简报里混入评审规则
- 前两项是当前修复目标；评审规则混入问题已在 TaskPool 工单修复。

## 方案

1. 在 `CompanyBackend` 里由主机读取事件 `detail` 的 `draft:` 文件，把正文和行号作为**只读数据**注入 Company prompt。
2. 把 Company 规则 prompt 收窄到只评估 draft，不再要求引用 policy/README 等外部事实。
3. 若红队仍要求 policy 等证据，增加显式路径的主机读盘回执，不放松红队。
4. 不改 K3.1 控制面文件；只在 Company 适配器和必要共享证据链上工作。

## 验收

- 同一 GitHub upstream 事件 → Company task `done`
- 红队 `verdict=pass` 或按规则可解释通过
- `jarvis why <run>` 有 done 回执
- 不重复派发、不重复外发
- 不降低现有 K1/红队/沙箱安全边界
